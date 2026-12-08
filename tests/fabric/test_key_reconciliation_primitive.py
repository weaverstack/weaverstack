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

Clustering is the same call. A Warehouse has no statement that alters it, so
whether a copy can be swapped into a table's place inside a procedure, with
its rows, its key and the views that read it, is Fabric's answer too.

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
from weaver.catalogue.tables import (
    KEY_CLUSTER,
    KEY_DICTIONARY,
    KEY_PRIMARY,
    KEY_TYPE_VOCABULARY,
)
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


def _declare(
    executor,
    columns: str | None,
    *,
    object_name: str = OBJECT,
    key_type: str = KEY_PRIMARY,
) -> None:
    """Leave ``_.KeyDictionary`` holding ``columns`` for the object, or nothing.

    Only rows of ``key_type`` are replaced. An empty ``columns`` is a row.
    """

    executor.execute_script(
        f"delete from [_].[KeyDictionary] where {_scoped(object_name)} "
        f"and [Key type] = N'{KEY_TYPE_VOCABULARY[key_type]}';"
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
                    "key_type": key_type,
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


def _cluster(executor, columns: str | None) -> None:
    """The object's ``Cluster by`` row: its columns, none of them, or no row."""

    _declare(executor, columns, key_type=KEY_CLUSTER)


@dataclass(frozen=True)
class Table:
    """The table under its name: which object, clustered by what, read how."""

    object_id: int
    clustering: str
    working: tuple[str, ...]
    through_view: int


def _table(executor) -> Table:
    # A system view and a user table cannot share a Warehouse query.
    (found,) = executor.query(f"select object_id(N'{TABLE}', 'U') as object_id")
    clustering = executor.query(
        "select c.name from sys.index_columns as ic "
        "join sys.columns as c on c.object_id = ic.object_id "
        "and c.column_id = ic.column_id "
        f"where ic.object_id = object_id(N'{TABLE}', 'U') "
        "and ic.data_clustering_ordinal > 0 order by ic.data_clustering_ordinal"
    )
    working = executor.query(
        f"select name from sys.tables where schema_id = schema_id(N'{SCHEMA}') "
        "and name like N'weaver[_]%' order by name"
    )
    (view,) = executor.query(f"select count(*) as n from [{SCHEMA}].[{VIEW}]")
    return Table(
        object_id=int(found["object_id"]),
        clustering=", ".join(str(row["name"]) for row in clustering),
        working=tuple(str(row["name"]) for row in working),
        through_view=int(view["n"]),
    )


def _clustered(executor, columns: str | None) -> Table:
    """Leave the table clustered by ``columns``, by the procedure under test."""

    _cluster(executor, columns or "")
    executor.execute_script(
        f"exec [_].[Reconcile keys] @object_name = N'{SCHEMA}.{OBJECT}'"
        f", @item_name = N'{ITEM.item_name}';"
    )
    table = _table(executor)
    assert table.clustering == (columns or ""), table
    return table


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
    _cluster(sql, None)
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


# --- clustering -----------------------------------------------------------------------


def _settled(executor, clustering: str | None) -> Table:
    """A loaded table with its declared key, clustered by ``clustering``."""

    _declare(executor, DECLARED)
    _constrain(executor, ("Region", "Customer id"), name=CONSTRAINT)
    _cluster(executor, None)
    _start(executor)
    assert _load(executor).succeeded
    return _clustered(executor, clustering)


@weaver_test(remote=True, resources={"tds"})
def test_a_load_clusters_a_table_and_keeps_its_rows_key_and_readers(estate):
    executor = estate.sql
    before = _settled(executor, None)
    _cluster(executor, "Region, Customer id")

    result = _load(executor)
    seen, table = _seen(executor, result), _table(executor)

    assert result.succeeded and result.repaired == "clustering"
    assert result.repair_error is None
    assert table.clustering == "Region, Customer id"
    # A copy took the table's place: another object, with the declared key,
    # the rows it held, and the view made before the swap still reading it.
    assert table.object_id != before.object_id
    assert (seen.key.name, seen.key.columns) == (CONSTRAINT, DECLARED)
    assert seen.rows == table.through_view == len(ROWS)
    assert table.working == ()


@weaver_test(remote=True, resources={"tds"})
def test_a_load_changes_and_removes_clustering(estate):
    executor = estate.sql
    first = _settled(executor, "Region")

    _cluster(executor, "Customer id, Region")
    changed = _load(executor)
    second = _table(executor)
    _cluster(executor, "")
    removed = _load(executor)
    third = _table(executor)

    assert changed.succeeded and changed.repaired == "clustering"
    assert second.clustering == "Customer id, Region"
    assert removed.succeeded and removed.repaired == "clustering"
    assert third.clustering == ""
    assert len({first.object_id, second.object_id, third.object_id}) == 3
    assert _seen(executor).rows == len(ROWS)


@weaver_test(remote=True, resources={"tds"})
def test_a_load_leaves_matching_and_undeclared_clustering_alone(estate):
    """No row says nothing about the table, never "remove the clustering"."""

    executor = estate.sql
    before = _settled(executor, "Region")

    matching = _load(executor)
    after_matching = _table(executor)
    _cluster(executor, None)
    silent = _load(executor)
    after_silent = _table(executor)

    for result in (matching, silent):
        assert result.succeeded and result.repaired is None
        assert result.repair_error is None
    # The same table object: nothing was copied.
    assert after_matching == before
    assert after_silent == before


@weaver_test(remote=True, resources={"tds"})
def test_a_swap_takes_the_declared_key_and_reports_both(estate):
    executor = estate.sql
    _settled(executor, None)
    _constrain(executor, ("Customer id",), name="PK_Wrong")
    _cluster(executor, "Region")

    result = _load(executor)
    seen = _seen(executor, result)

    assert result.succeeded and result.repaired == "clustering, primary key"
    assert (seen.key.name, seen.key.columns) == (CONSTRAINT, DECLARED)
    assert _table(executor).clustering == "Region"


@weaver_test(remote=True, resources={"tds"})
def test_clustering_that_cannot_be_built_is_reported_and_the_load_goes_on(estate):
    executor = estate.sql
    before = _settled(executor, "Region")
    key = _key(executor)
    _cluster(executor, "No such column")
    _start(executor, rows=[*ROWS, ("c3", "east", "Three")])

    result = _load(executor)
    seen = _seen(executor, result)

    # The copy was rolled back: the same table and constraint, and no working
    # table left behind. The load then ran on the table as it was.
    assert result.succeeded and result.repaired is None
    assert "could not be clustered by (No such column)" in result.repair_error
    assert _table(executor) == Table(
        before.object_id, "Region", (), through_view=len(ROWS) + 1
    )
    assert seen.key == key
    assert seen.rows == len(ROWS) + 1


@weaver_test(remote=True, resources={"tds"})
def test_the_entry_point_records_a_repair_in_the_log(estate):
    executor = estate.sql
    _settled(executor, None)
    _cluster(executor, "Region")

    executor.execute_script(f"exec [_].[Load] @object_name = N'{SCHEMA}.{OBJECT}';")

    (logged,) = executor.query(
        "select top (1) [Message] as message, [Result] as result from [_].[Log] "
        f"where [Schema name] = N'{SCHEMA}' and [Object name] = N'{OBJECT}' "
        "order by [Completed datetime] desc"
    )
    assert _table(executor).clustering == "Region"
    assert logged["message"] == "Repaired before the load: clustering"
