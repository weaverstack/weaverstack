"""``_.[Reconcile keys]``, executed against a real Fabric Warehouse.

A primitive test: the table is built from ``create_ddl()``, its load procedure
is installed from ``create_load()``, the key it declares is written to
``_.KeyDictionary`` as a build would publish it, and the procedures are then
executed directly.

Only a Warehouse can answer these. What its system views report for a key
constraint that is not enforced, whether a constraint can be dropped and added
in one transaction inside a procedure, and whether the load that follows runs
on the repaired table are Fabric's answers.

The declared key is two columns in an order that is not the table's column
order, so a repair that took the columns in table order would be seen.

One table serves every claim. Each test puts the table's constraint and its
dictionary row into the state its claim starts from, so none depends on the
test before it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from sql_support import (
    PROCEDURE_ITEM,
    WORKING_TABLES,
    drop_load_script,
    drop_tables,
    entry_point_script,
    forget_installations,
    forget_runtime_state,
    prepare_hand_installed,
)
from support.weaver_test import weaver_test

from weaver.catalogue.render import InstallationScope, render_merge
from weaver.catalogue.tables import KEY_DICTIONARY, KEY_PRIMARY
from weaver.declaration import read_source_document
from weaver.declaration.model import WAREHOUSE, WeaverItemId
from weaver.declaration.tsql_load import (
    PROCEDURE_RESULT_PARAMETERS,
    logical_result_row,
)
from weaver.runtime import LoadResult

SCHEMA = "DWG"
OBJECT = "KeyedCustomer"
RAW = f"{OBJECT}Raw"
VIEW = f"{OBJECT}View"
TABLE = f"[{SCHEMA}].[{OBJECT}]"
ITEM = WeaverItemId(*PROCEDURE_ITEM)

DECLARED = "Region, Customer id"
CONSTRAINT = f"PK_{OBJECT}"

SOURCE = f"""/*
Table ID: {SCHEMA}.{OBJECT}

Description: Customers.

Lineage: The sales system.

Primary key: {DECLARED}

Reject percentage threshold: 100

Schema:
  Customer id: varchar(50)
  Region: varchar(50)
  Customer name: varchar(200)
*/
select [Customer id], [Region], [Customer name] from [{SCHEMA}].[{RAW}]
"""

ROWS = [("c1", "north", "One"), ("c2", "south", "Two")]


@dataclass(frozen=True)
class Key:
    """A table's primary key constraint as its system views report it."""

    name: str
    columns: str
    constraint_id: int


@dataclass(frozen=True)
class Seen:
    """What one transition left: the key, and the rows in the target."""

    key: Key | None
    rows: int
    result: Any = None


def _scoped(object_name: str) -> str:
    return (
        f"[Item type] = N'{ITEM.item_type}' and [Item name] = N'{ITEM.item_name}' "
        f"and [Schema name] = N'{SCHEMA}' and [Object name] = N'{object_name}'"
    )


def _declare(executor, columns: str | None, *, object_name: str = OBJECT) -> None:
    """Leave ``_.KeyDictionary`` holding ``columns`` for the object, or nothing."""

    executor.execute_script(
        f"delete from [_].[KeyDictionary] where {_scoped(object_name)};"
    )
    if columns is None:
        return
    executor.execute_script(
        render_merge(
            KEY_DICTIONARY,
            [
                {
                    "item_type": ITEM.item_type,
                    "item_name": ITEM.item_name,
                    "schema_name": SCHEMA,
                    "object_name": object_name,
                    "key_type": KEY_PRIMARY,
                    "column_set": columns,
                    "signature": "test",
                }
            ],
            scope=InstallationScope(ITEM.item_type, ITEM.item_name),
        )
    )


def _constrain(executor, columns: tuple[str, ...] | None, *, name: str) -> None:
    """Leave the table with exactly this constraint, or with none."""

    statements = [
        "declare @held nvarchar(128) = (select name from sys.key_constraints "
        f"where parent_object_id = object_id(N'{TABLE}') and type = 'PK');",
        "declare @drop nvarchar(max) = "
        f"N'alter table {TABLE} drop constraint ' + quotename(@held);",
        "if @held is not null exec sys.sp_executesql @drop;",
    ]
    if columns is not None:
        listed = ", ".join(f"[{column}]" for column in columns)
        statements.append(
            f"alter table {TABLE} add constraint [{name}] "
            f"primary key nonclustered ({listed}) not enforced;"
        )
    executor.execute_script("\n".join(statements))


def _key(executor) -> Key | None:
    rows = executor.query(
        "select k.name as constraint_name, k.object_id as constraint_id, "
        "string_agg(convert(nvarchar(max), c.name), N', ') "
        "within group (order by ic.key_ordinal) as key_columns "
        "from sys.key_constraints as k "
        "join sys.index_columns as ic on ic.object_id = k.parent_object_id "
        "and ic.index_id = k.unique_index_id "
        "join sys.columns as c on c.object_id = ic.object_id "
        "and c.column_id = ic.column_id "
        f"where k.parent_object_id = object_id(N'{TABLE}') and k.type = 'PK' "
        "group by k.name, k.object_id"
    )
    if not rows:
        return None
    (row,) = rows
    return Key(
        name=str(row["constraint_name"]),
        columns=str(row["key_columns"]),
        constraint_id=int(row["constraint_id"]),
    )


def _seen(executor, result=None) -> Seen:
    (counted,) = executor.query(f"select count(*) as n from {TABLE}")
    return Seen(key=_key(executor), rows=int(counted["n"]), result=result)


def _start(executor, rows=ROWS) -> None:
    """An empty target, nothing recorded, and ``rows`` waiting in the source."""

    values = ", ".join("(" + ", ".join(f"'{v}'" for v in row) + ")" for row in rows)
    executor.execute_script(
        f"delete from {TABLE};\n"
        f"delete from [{SCHEMA}].[{RAW}];\n"
        + forget_runtime_state(SCHEMA, OBJECT)
        + "\n".join(drop_tables(SCHEMA, OBJECT, WORKING_TABLES))
        + f"\ninsert into [{SCHEMA}].[{RAW}] "
        f"([Customer id], [Region], [Customer name]) values {values};"
    )


def _load(executor) -> LoadResult:
    """The object's own procedure, which is what an orchestrated run calls."""

    return LoadResult.from_row(
        logical_result_row(
            executor.call_procedure(
                f"[_].[Load {SCHEMA}.{OBJECT}]",
                inputs=(("fault_tolerant", 0),),
                outputs=PROCEDURE_RESULT_PARAMETERS,
            )
        )
    )


def _drop(executor) -> None:
    executor.execute_script(
        f"drop view if exists [{SCHEMA}].[{VIEW}];\n"
        + drop_load_script(SCHEMA, OBJECT, also=("Raw",))
    )


@dataclass(frozen=True)
class Estate:
    """The executor, and the key the table had as ``create_ddl()`` built it."""

    sql: Any
    built: Key | None


@pytest.fixture(scope="module")
def estate(clean_disposable_warehouse, fabric_workspace, fabric_initialise_catalogue):
    """The built table, its installed load and Weaver's own procedures."""

    fabric_initialise_catalogue()
    warehouse = clean_disposable_warehouse
    sql = warehouse.executor
    document = read_source_document(
        f"{SCHEMA}.{OBJECT}.sql", SOURCE.encode("utf-8"), WAREHOUSE
    )
    prepare_hand_installed(
        sql,
        SCHEMA,
        fabric_workspace.catalogue_item.name,
        physical_item=warehouse.item,
        workspace_name=fabric_workspace.workspace,
    )
    _drop(sql)
    sql.execute_script(
        f"create table [{SCHEMA}].[{RAW}] ([Customer id] varchar(50) null, "
        "[Region] varchar(50) null, [Customer name] varchar(200) null);"
    )
    sql.execute_script(document.create_ddl().content)
    built = _key(sql)
    sql.execute_script(document.create_load(item=ITEM).payload.decode("utf-8"))
    sql.execute_script(entry_point_script("Load"))
    sql.execute_script(f"create view [{SCHEMA}].[{VIEW}] as select * from {TABLE};")
    yield Estate(sql, built)
    _declare(sql, None)
    _declare(sql, None, object_name=VIEW)
    _drop(sql)
    forget_installations(sql)


@weaver_test(remote=True)
def test_a_built_table_has_the_key_a_dictionary_row_would_declare(estate):
    """The premise of every claim below: Build's key reads back as declared.

    The dictionary's column set and the system views' columns are compared as
    text, so Build's own constraint has to read back in exactly that form. The
    key was read when the estate was built, before any claim changed it.
    """

    assert (estate.built.name, estate.built.columns) == (CONSTRAINT, DECLARED)


@weaver_test(remote=True, resources={"tds"})
def test_a_load_leaves_a_matching_key_untouched(estate):
    executor = estate.sql
    _declare(executor, DECLARED)
    _constrain(executor, ("Region", "Customer id"), name=CONSTRAINT)
    before = _key(executor)
    _start(executor)

    seen = _seen(executor, _load(executor))

    # The same constraint object: nothing was dropped and added again.
    assert seen.key == before
    assert seen.result.succeeded and seen.rows == len(ROWS)


@weaver_test(remote=True, resources={"tds"})
def test_a_load_restores_a_missing_key_before_it_writes(estate):
    executor = estate.sql
    _declare(executor, DECLARED)
    _constrain(executor, None, name=CONSTRAINT)
    _start(executor)

    seen = _seen(executor, _load(executor))

    assert (seen.key.name, seen.key.columns) == (CONSTRAINT, DECLARED)
    assert seen.result.succeeded and seen.rows == len(ROWS)


@weaver_test(remote=True, resources={"tds"})
def test_a_load_replaces_a_wrong_key(estate):
    executor = estate.sql
    _declare(executor, DECLARED)
    _constrain(executor, ("Customer id",), name="PK_Wrong")
    _start(executor)

    seen = _seen(executor, _load(executor))

    assert (seen.key.name, seen.key.columns) == (CONSTRAINT, DECLARED)
    assert seen.result.succeeded and seen.rows == len(ROWS)


@weaver_test(remote=True, resources={"tds"})
def test_a_table_the_dictionary_is_silent_about_keeps_what_it_has(estate):
    """No row means no declaration to enforce, never "drop the key"."""

    executor = estate.sql
    _declare(executor, None)
    _constrain(executor, ("Customer id",), name="PK_Kept")
    before = _key(executor)
    _start(executor)

    seen = _seen(executor, _load(executor))

    assert seen.key == before
    assert seen.result.succeeded and seen.rows == len(ROWS)


@weaver_test(remote=True, resources={"tds"})
def test_a_key_that_cannot_be_built_fails_the_load_before_it_writes(estate):
    executor = estate.sql
    _declare(executor, "Region, No such column")
    _constrain(executor, ("Region", "Customer id"), name=CONSTRAINT)
    before = _key(executor)
    _start(executor)

    with pytest.raises(Exception, match="could not be given its declared primary key"):
        _load(executor)
    seen = _seen(executor)

    # The drop was rolled back with the add that failed, and nothing loaded.
    assert seen.key == before
    assert seen.rows == 0


@weaver_test(remote=True, resources={"tds"})
def test_a_hand_call_and_the_entry_point_repair_too(estate):
    """``@item_name`` omitted is recovered from ``_.Installation``."""

    executor = estate.sql
    _declare(executor, DECLARED)
    _constrain(executor, None, name=CONSTRAINT)
    executor.execute_script(
        f"exec [_].[Reconcile keys] @object_name = N'{SCHEMA}.{OBJECT}';"
    )
    by_hand = _key(executor)

    _constrain(executor, None, name=CONSTRAINT)
    _start(executor)
    executor.execute_script(f"exec [_].[Load] @object_name = N'{SCHEMA}.{OBJECT}';")
    through_entry_point = _seen(executor)

    assert (by_hand.name, by_hand.columns) == (CONSTRAINT, DECLARED)
    assert through_entry_point.key.columns == DECLARED
    assert through_entry_point.rows == len(ROWS)


@weaver_test(remote=True, resources={"tds"})
def test_an_address_that_is_not_a_table_is_left_alone(estate):
    """A mirror's borrowed object is a view with its source's dictionary row."""

    executor = estate.sql
    _declare(executor, DECLARED, object_name=VIEW)

    executor.execute_script(
        f"exec [_].[Reconcile keys] @object_name = N'{SCHEMA}.{VIEW}'"
        f", @item_name = N'{ITEM.item_name}';"
    )

    (row,) = executor.query(
        f"select count(*) as n from sys.views where object_id = "
        f"object_id(N'[{SCHEMA}].[{VIEW}]')"
    )
    assert int(row["n"]) == 1
