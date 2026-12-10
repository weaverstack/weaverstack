"""``Track changes`` on each engine, beside a twin that is switched on in place.

:func:`run` is given a Session and drives the public operations over one
project. Each engine holds a Table declared ``Track changes: true`` and a twin
that differs only in that header, loaded from one landed source. After six
loads the twins are switched on with their data kept, and loaded once more.

.. code-block:: text

    Lakehouse   Sales.Tracked     Python, a full load, tracked
                Sales.Twin        the same, untracked
                Sales.Window      Python, incremental, claiming the keys its
                                  source withdrew, with a unique key, tracked
                Sales.WindowTwin  the same, untracked
                Sales.Current     reads Sales.Tracked's current rows
    Warehouse   Sales.Tracked     T-SQL, incremental by its bookmark, claiming
                                  deletes, with a unique key, tracked
                Sales.Twin        the same, untracked

    1  Build, Load                 one row a key
    2  Load a change, a removal    the replaced and the removed row stay, ended
       and a new key
    3  Load the removed key again  it takes the load's instant; the load is
       and a key taking an amount  not refused where the amount is a unique
       only an ended row holds     key, because an ended row holds none
    4  Load, unchanged             nothing is written
    5  Load a removal too large    refused, and nothing is written
    6  Reload                      the ended rows go; the bookmark starts again
    7  Build, the twins switched   each twin keeps every row and its Bookmark
       on and named in no_rebuild  and is set to load; the Build touches no
                                   table and records the tracked key and
                                   clustering
    8  Load a change, a removal    each twin is first clustered, and a
       and a new key               Warehouse twin keyed; it then ends the
                                   replaced and the removed row at one instant
                                   and keeps them

A desktop calls it with its ``ConsoleSession``; Fabric is sent this module's
source and calls it with a ``NotebookSession``. It imports only Weaver and the
standard library, so both positions run the same code and are held to the same
expectations (:func:`assert_journey`). Each step is read once, as one payload.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

SCHEMA = "Sales"
LAKE = "Lakehouse/Sales"
HOUSE = "Warehouse/Reporting"
SOURCE = "OrderSource"
TRACKED = "Tracked"
TWIN = "Twin"
WINDOW = "Window"
WINDOW_TWIN = "WindowTwin"
READER = "Current"
PAIR = (TRACKED, TWIN)
WINDOW_PAIR = (WINDOW, WINDOW_TWIN)
#: The Tables that start untracked. Step 7 switches each on, named in
#: ``no_rebuild`` so that its data is kept.
TWINS = (TWIN, WINDOW_TWIN)
#: Each twin by its full name: both engines hold a ``Sales.Twin``.
NO_REBUILD = (
    *(f"{LAKE}/Tables/{SCHEMA}.{name}" for name in TWINS),
    f"{HOUSE}/{SCHEMA}.{TWIN}",
)

#: The incremental pairs declare it. An incremental load is refused where a
#: row it writes takes a value another key's row holds.
UNIQUE_KEYS = "Unique keys:\n  - Amount\n\n"

#: The delete datetime of a current row, as both engines' evidence spells it.
LIVE = "9999-12-31 23:59:59.999999"

#: A load removing more than this share of a table's current rows is refused.
#: Step 5 removes 7 of 31 current rows, 22.6%, and is refused. Counted against
#: every row a tracked table holds by then, 34, it would be 20.6% and pass.
DELETE_LIMIT = 22
STABILITY_ROWS = 10

#: The six loads the twins make untracked, then the Build that switches them
#: on and the load after it.
STEPS = ("1", "2", "3", "4", "5", "6")
SWITCH, AFTER = "7", "8"

# --- the source at each step ----------------------------------------------------------

CHANGED, REMOVED, ADDED = 2, 3, 31
#: At step 3 this key takes the amount ``CHANGED`` gave up at step 2, which
#: by then only an ended row holds.
RETAKES = 4
REFUSED = tuple(range(20, 27))
#: What step 8's load changes, removes and adds, once every Table is tracked.
CHANGED_AGAIN, REMOVED_AGAIN, ADDED_AGAIN = 5, 6, 32


def _states():
    """What the source holds before each step's load: ``{key: [region, amount]}``."""

    first = {key: [f"R{key % 5}", key * 10] for key in range(1, 31)}
    second = {key: value for key, value in first.items() if key != REMOVED}
    second[CHANGED] = [first[CHANGED][0], 999]
    second[ADDED] = ["R1", ADDED * 10]
    third = {
        **second,
        REMOVED: first[REMOVED],
        RETAKES: [first[RETAKES][0], first[CHANGED][1]],
    }
    fifth = {key: value for key, value in third.items() if key not in REFUSED}
    eighth = {key: value for key, value in fifth.items() if key != REMOVED_AGAIN}
    eighth[CHANGED_AGAIN] = [fifth[CHANGED_AGAIN][0], 888]
    eighth[ADDED_AGAIN] = ["R2", ADDED_AGAIN * 10]
    return {
        "1": first,
        "2": second,
        "3": third,
        "4": third,
        "5": fifth,
        "6": fifth,
        SWITCH: fifth,
        AFTER: eighth,
    }


STATES = _states()

#: What each step's load does to the tracked Table and to its twin: the keys it
#: inserts, changes and removes. ``None`` is a load that is refused.
COUNTS = {
    "1": [30, 0, 0],
    "2": [1, 1, 1],
    "3": [1, 1, 0],
    "4": [0, 0, 0],
    "5": None,
    "6": [24, 0, 0],
    AFTER: [1, 1, 1],
}

#: The ended rows the tracked Table holds after each step. After step 8 its
#: twin holds as many.
ENDED = {"1": 0, "2": 2, "3": 3, "4": 3, "5": 3, "6": 0, SWITCH: 0, AFTER: 2}


def _rows(state):
    return [[key, *state[key]] for key in sorted(state)]


# --- the project ----------------------------------------------------------------------


def _headers(tracked):
    return (
        ("Track changes: true\n\n" if tracked else "")
        + f"Delete percentage threshold: {DELETE_LIMIT}\n\n"
        + f"Stability row threshold: {STABILITY_ROWS}\n"
    )


def _lake_table(name, tracked):
    return f'''"""
Table ID: {SCHEMA}.{name}

Description: Orders, loaded whole from the landed source.

Lineage: The landed orders in dbo.

Dependencies: []

Primary key: OrderId

Identity: OrderKey

{_headers(tracked)}
Schema:
  OrderId: bigint
  Region: string
  Amount: bigint
"""

from weaver import Table


class {SCHEMA}__{name}(Table):
    def read(self):
        return self.spark.table(self.lakehouse.qualify("dbo", "{SOURCE}"))
'''


def _lake_window(name, tracked):
    return f'''"""
Table ID: {SCHEMA}.{name}

Description: Orders, loaded as a window with the keys the source withdrew.

Lineage: The landed orders in dbo.

Dependencies: []

Primary key: OrderId

{UNIQUE_KEYS}Identity: OrderKey

Incremental: true

{_headers(tracked)}
Schema:
  OrderId: bigint
  Region: string
  Amount: bigint
"""

from weaver import Table


class {SCHEMA}__{name}(Table):
    def read(self):
        source = self.spark.table(self.lakehouse.qualify("dbo", "{SOURCE}"))
        keys = self.primary_key_columns()
        held = self.dataframe(is_current=True).select(*keys)
        return source, held.subtract(source.select(*keys))
'''


def _lake_reader():
    return f'''"""
Table ID: {SCHEMA}.{READER}

Description: The orders the tracked Table holds now.

Lineage: ${SCHEMA}.{TRACKED}

Primary key: OrderId

Schema:
  OrderId: bigint
  Region: string
  Amount: bigint
"""

from Tables.{SCHEMA}__{TRACKED} import {SCHEMA}__{TRACKED}

from weaver import Table


class {SCHEMA}__{READER}(Table):
    def read(self):
        return {SCHEMA}__{TRACKED}(self).dataframe(is_current=True)
'''


def _house_table(name, tracked):
    changed = "(@bookmark is null or Changed > @bookmark)"
    return f"""/*
Table ID: {SCHEMA}.{name}

Description: Orders, loaded by what the landed source changed since the bookmark.

Lineage: The landed orders in dbo, since this table's bookmark.

Dependencies:
  - _.Bookmark

Primary key: OrderId

{UNIQUE_KEYS}Identity: OrderKey

Incremental: true

{_headers(tracked)}
Schema:
  OrderId: int
  Region: varchar(20)
  Amount: int
*/
declare @bookmark datetime2(6) = (
    select b.[Bookmark datetime]
      from [_].[Bookmark] as b
     where b.[Item type] = 'Warehouse'
       and b.[Item name] = '{HOUSE.split("/")[1]}'
       and b.[Schema name] = '{SCHEMA}'
       and b.[Object name] = '{name}'
);

select cast(OrderId as int) as OrderId
     , cast(Region as varchar(20)) as Region
     , cast(Amount as int) as Amount
  from [dbo].[{SOURCE}]
 where Removed = 0
   and {changed};

select cast(OrderId as int) as OrderId
  from [dbo].[{SOURCE}]
 where Removed = 1
   and {changed};
"""


def write_project(root, *, switched=False) -> None:
    """Write both items: each tracked Table beside its twin.

    ``switched`` writes the twins declared ``Track changes: true`` too.
    """

    lake = Path(root) / "Lakehouse" / LAKE.split("/")[1]
    house = Path(root) / "Warehouse" / HOUSE.split("/")[1]
    schema = f"Schema ID: {SCHEMA}\nDescription: Orders.\n"
    files = {
        lake / "schemas" / f"{SCHEMA}.yml": schema,
        house / "schemas" / f"{SCHEMA}.yml": schema,
        lake / "Tables" / f"{SCHEMA}__{TRACKED}.py": _lake_table(TRACKED, True),
        lake / "Tables" / f"{SCHEMA}__{TWIN}.py": _lake_table(TWIN, switched),
        lake / "Tables" / f"{SCHEMA}__{WINDOW}.py": _lake_window(WINDOW, True),
        lake / "Tables" / f"{SCHEMA}__{WINDOW_TWIN}.py": _lake_window(
            WINDOW_TWIN, switched
        ),
        lake / "Tables" / f"{SCHEMA}__{READER}.py": _lake_reader(),
        house / f"{SCHEMA}.{TRACKED}.sql": _house_table(TRACKED, True),
        house / f"{SCHEMA}.{TWIN}.sql": _house_table(TWIN, switched),
    }
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


# --- landing the source ---------------------------------------------------------------


def land_lake(spark, workspace_name, lakehouse, rows) -> None:
    """Replace the Lakehouse's landed source with ``rows``."""

    dbo = f"`{workspace_name}`.`{lakehouse}`.`dbo`"
    values = ", ".join(f"({key}, '{region}', {amount})" for key, region, amount in rows)
    spark.sql(f"CREATE SCHEMA IF NOT EXISTS {dbo}")
    spark.sql(
        f"CREATE OR REPLACE TABLE {dbo}.`{SOURCE}` USING delta AS "
        "SELECT cast(OrderId AS bigint) AS OrderId, Region, "
        "cast(Amount AS bigint) AS Amount "
        f"FROM VALUES {values} AS landed(OrderId, Region, Amount)"
    )


def house_landing(before, after) -> list[str]:
    """The statements that move the Warehouse's landed source to ``after``.

    The source keeps a removed key, marked, and stamps each row it changes with
    the Warehouse's clock, which is the clock a bookmark is read from.
    """

    table = f"[dbo].[{SOURCE}]"

    def keys(found):
        return ", ".join(str(key) for key in sorted(found))

    statements = []
    if before is None:
        before = {}
        statements += [
            f"drop table if exists {table};",
            f"create table {table} (OrderId int not null, Region varchar(20), "
            "Amount int, Removed bit not null, Changed datetime2(6));",
        ]
    written = [key for key in after if after[key] != before.get(key)]
    removed = [key for key in before if key not in after]
    if written:
        values = ", ".join(
            f"({key}, '{after[key][0]}', {after[key][1]}, 0, null)"
            for key in sorted(written)
        )
        statements += [
            f"delete from {table} where OrderId in ({keys(written)});",
            f"insert into {table} (OrderId, Region, Amount, Removed, Changed) "
            f"values {values};",
        ]
    if removed:
        statements.append(
            f"update {table} set Removed = 1, Changed = null "
            f"where OrderId in ({keys(removed)});"
        )
    statements.append(
        f"update {table} set Changed = sysutcdatetime() where Changed is null;"
    )
    return statements


# --- what each step is read as --------------------------------------------------------


def _plain(value):
    return json.loads(json.dumps(value, default=str))


def lake_evidence(spark, workspace_name, lakehouse):
    """Every row of the Lakehouse Tables, and how each is laid out and written.

    A row is ``[key, region, amount, identity, inserted, updated, deleted]``.
    """

    def named(name):
        return f"`{workspace_name}`.`{lakehouse}`.`{SCHEMA}`.`{name}`"

    def decoded(value):
        return json.loads(value) if isinstance(value, str) else value

    def instant(column):
        return f"date_format({column}, 'yyyy-MM-dd HH:mm:ss.SSSSSS')"

    tables = {}
    for name in (*PAIR, *WINDOW_PAIR):
        detail = spark.sql(f"DESCRIBE DETAIL {named(name)}").collect()[0].asDict()
        history = spark.sql(f"DESCRIBE HISTORY {named(name)}").collect()
        rows = spark.sql(
            "SELECT OrderId, Region, Amount, OrderKey, "
            f"{instant('row_insert_datetime')} AS inserted, "
            f"{instant('row_update_datetime')} AS updated, "
            f"{instant('row_delete_datetime')} AS deleted "
            f"FROM {named(name)}"
        ).collect()
        tables[name] = {
            "rows": sorted(list(row) for row in rows),
            "clustering": list(decoded(detail.get("clusteringColumns")) or []),
            "operations": [
                row["operation"] for row in sorted(history, key=lambda r: r["version"])
            ],
        }
    reader = spark.sql(f"SELECT OrderId, Region, Amount FROM {named(READER)}").collect()
    return {"tables": tables, "reader": sorted(list(row) for row in reader)}


def lake_step(spark, workspace_name, lakehouse, *, observe, land):
    """Read the Lakehouse as a load left it, then land the next load's source."""

    seen = lake_evidence(spark, workspace_name, lakehouse) if observe else {}
    if land is not None:
        land_lake(spark, workspace_name, lakehouse, land)
    return seen


def _house_evidence(session, warehouse):
    from weaver.targets import ItemRef, WarehouseTarget

    where = f"t.schema_id = schema_id(N'{SCHEMA}')"

    def instant(column):
        return f"convert(varchar(26), [{column}], 121)"

    def rows(name):
        return (
            "select [OrderId], [Region], [Amount], [OrderKey], "
            f"{instant('Row insert datetime')} as inserted, "
            f"{instant('Row update datetime')} as updated, "
            f"{instant('Row delete datetime')} as deleted "
            f"from [{SCHEMA}].[{name}]"
        )

    # A system view and a user table cannot share a Warehouse query.
    keys, clustering, tracked, twin = session.query_tsql_sets(
        [
            "select t.name as table_name, c.name from sys.key_constraints as k "
            "inner join sys.tables as t on t.object_id = k.parent_object_id "
            "inner join sys.index_columns as ic on ic.object_id = t.object_id "
            "and ic.index_id = k.unique_index_id "
            "inner join sys.columns as c on c.object_id = ic.object_id "
            "and c.column_id = ic.column_id "
            f"where {where} and k.type = 'PK' order by t.name, ic.key_ordinal",
            "select t.name as table_name, c.name from sys.index_columns as ic "
            "inner join sys.columns as c on c.object_id = ic.object_id "
            "and c.column_id = ic.column_id "
            "inner join sys.tables as t on t.object_id = ic.object_id "
            f"where {where} and ic.data_clustering_ordinal > 0 "
            "order by t.name, ic.data_clustering_ordinal",
            rows(TRACKED),
            rows(TWIN),
        ],
        target=WarehouseTarget(ItemRef(warehouse)),
    )
    found = {name: {"key": [], "clustering": []} for name in PAIR}
    for row in keys:
        found[str(row["table_name"])]["key"].append(str(row["name"]))
    for row in clustering:
        found[str(row["table_name"])]["clustering"].append(str(row["name"]))
    columns = ("OrderId", "Region", "Amount", "OrderKey")
    for name, held in ((TRACKED, tracked), (TWIN, twin)):
        found[name]["rows"] = sorted(
            [*(row[column] for column in columns), *(row[at] for at in _INSTANTS)]
            for row in held
        )
    return {"tables": found}


_INSTANTS = ("inserted", "updated", "deleted")


def _catalogue_evidence(session, catalogue):
    from weaver.targets import ItemRef, WarehouseTarget

    items = f"(N'{LAKE.split('/')[1]}', N'{HOUSE.split('/')[1]}')"
    same = " and ".join(
        f"{{other}}.[{column}] = s.[{column}]"
        for column in ("Item type", "Item name", "Schema name", "Object name")
    )
    key = same.replace("s.[", "d.[")
    state, dictionary = session.query_tsql_sets(
        [
            "select s.[Item type] as item, s.[Object name] as o, "
            "s.[Result] as result, "
            "convert(varchar(26), b.[Bookmark datetime], 121) as bookmark, "
            "l.[Rows inserted] as inserted, l.[Rows updated] as updated, "
            "l.[Rows deleted] as deleted "
            "from [_].[LoadStatus] as s "
            f"left join [_].[Bookmark] as b on {same.format(other='b')} "
            f"left join [_].[LoadStatistic] as l on {same.format(other='l')} "
            "and l.[Workflow ID] = s.[Workflow ID] "
            f"where s.[Item name] in {items}",
            "select d.[Item type] as item, d.[Object name] as o, "
            "d.[Track changes] as track_changes, "
            "p.[Column set] as primary_key, c.[Column set] as cluster_by "
            "from [_].[TableDictionary] as d "
            f"left join [_].[KeyDictionary] as p on {key.format(other='p')} "
            "and p.[Key type] = N'Primary key' "
            f"left join [_].[KeyDictionary] as c on {key.format(other='c')} "
            "and c.[Key type] = N'Cluster by' "
            f"where d.[Item name] in {items}",
        ],
        target=WarehouseTarget(ItemRef(catalogue)),
    )
    return {
        "state": {
            f"{row['item']}/{row['o']}": {
                "result": row["result"],
                "bookmark": row["bookmark"],
                "counts": [row["inserted"], row["updated"], row["deleted"]],
            }
            for row in state
        },
        "dictionary": {
            f"{row['item']}/{row['o']}": [
                row["cluster_by"],
                row["track_changes"],
                row["primary_key"],
            ]
            for row in dictionary
        },
    }


def _loaded(report):
    """A load's outcome and what each object's load counted."""

    return {
        "succeeded": bool(report.succeeded),
        "nodes": {
            node.logical_id: {
                "status": node.status,
                "result": None if node.result is None else node.result.as_row(),
                "messages": [message.message for message in node.messages],
            }
            for node in report.nodes
            if node.logical_id
        },
    }


def _built(result):
    """A Build's outcome, and each action's with when it started and ended."""

    def instant(value):
        return None if value is None else value.isoformat(timespec="microseconds")

    return {
        "succeeded": bool(result.succeeded),
        "actions": {
            action.action_id: [
                action.status,
                action.error_message,
                instant(action.started_at),
                instant(action.finished_at),
            ]
            for action in result.installation_report.action_results()
        },
    }


def run(session, *, position, root, lakehouse, warehouse, catalogue, lake):
    """Drive the eight steps from ``position``; return what each step left.

    ``lake(observe=..., land=...)`` reads the Lakehouse where Spark is and then
    replaces its landed source, in one submission (:func:`lake_step`).
    """

    import weaver
    from weaver.targets import ItemRef, WarehouseTarget

    items = [f"{LAKE}=Lakehouse/{lakehouse}", f"{HOUSE}=Warehouse/{warehouse}"]
    seen = {"position": position, "seconds": {}, "steps": {}}

    def timed(label, operation):
        started = time.monotonic()
        result = operation()
        seen["seconds"][label] = round(time.monotonic() - started, 1)
        return result

    def land_house(before, after):
        for statement in house_landing(before, after):
            session.execute_tsql(statement, target=WarehouseTarget(ItemRef(warehouse)))

    write_project(root)
    lake(observe=False, land=_rows(STATES["1"]))
    land_house(None, STATES["1"])
    built = timed(
        "build", lambda: weaver.build(str(root), items=items, session=session)
    )
    failed = [
        [action.action_id, action.status, action.error_message]
        for action in built.installation_report.action_results()
        if action.status != "succeeded"
    ]
    # Nothing can be loaded from a Build that did not finish, so the journey
    # ends here with what failed.
    assert built.succeeded and not failed, failed

    def left(step, following):
        """What ``step`` left, read once, before the next step's source lands."""

        moves = following is not None and STATES[following] != STATES[step]
        evidence = {
            "lake": lake(
                observe=True, land=_rows(STATES[following]) if moves else None
            ),
            "house": _house_evidence(session, warehouse),
            "catalogue": _catalogue_evidence(session, catalogue),
        }
        if moves:
            land_house(STATES[step], STATES[following])
        return evidence

    def load(step, **options):
        loaded = timed(
            f"load {step}",
            lambda: weaver.load([LAKE, HOUSE], session=session, **options),
        )
        return {"loaded": _loaded(loaded)}

    #: A refusal is returned, and every load is attempted, where the run
    #: tolerates faults.
    options = {"5": {"fault_tolerant": True}, "6": {"reload": True}}
    for step, following in zip(STEPS, (*STEPS[1:], SWITCH), strict=True):
        seen["steps"][step] = {
            **load(step, **options.get(step, {})),
            **left(step, following),
        }

    # 7. The twins start tracking changes. Named in no_rebuild, each keeps its
    # data. The Build's outcome is read with the rest, so a failed one is
    # reported with what it left.
    write_project(root, switched=True)
    switched = timed(
        f"build {SWITCH}",
        lambda: weaver.build(
            str(root),
            items=items,
            session=session,
            no_rebuild=list(NO_REBUILD),
        ),
    )
    seen["steps"][SWITCH] = {"built": _built(switched), **left(SWITCH, AFTER)}
    seen["steps"][AFTER] = {**load(AFTER), **left(AFTER, None)}
    return _plain(seen)


# --- what both positions are held to --------------------------------------------------


def assert_row_model(rows, *, ended) -> None:
    """The rows of one tracked Table are whole versions of its keys.

    No key has two current rows. No version is empty or runs backwards, and no
    two versions of a key overlap. A changed key's new version begins at the
    instant its last one ended and carries its insert datetime; a key that is
    new, or back after its removal, begins a run at its own instant. Every row
    has an identity value of its own.
    """

    versions = {}
    for row in rows:
        versions.setdefault(row[0], []).append(row)
    for key, held in versions.items():
        held.sort(key=lambda row: row[5])
        assert [row[6] for row in held[:-1]].count(LIVE) == 0, (key, held)
        began, last_ended = None, None
        for row in held:
            inserted, updated, deleted = row[4:]
            assert updated < deleted, (key, row)
            if updated != last_ended:
                assert last_ended is None or last_ended < updated, (key, held)
                began = updated
            assert inserted == began, (key, held)
            last_ended = deleted
    assert sum(row[6] != LIVE for row in rows) == ended, rows
    identities = [row[3] for row in rows]
    assert None not in identities and len(set(identities)) == len(rows), identities


def _current(rows):
    return sorted(row[:3] for row in rows if row[6] == LIVE)


def _of(rows, key):
    return sorted((row for row in rows if row[0] == key), key=lambda row: row[5])


def _node(loaded, item, name):
    found = [
        node
        for identity, node in loaded["nodes"].items()
        if identity.startswith(f"{item}/") and identity.endswith(f"{SCHEMA}.{name}")
    ]
    assert len(found) == 1, (item, name, sorted(loaded["nodes"]))
    return found[0]


def _counted(node):
    result = node["result"]
    return [result["rows_inserted"], result["rows_updated"], result["rows_deleted"]]


def assert_journey(seen):
    steps = seen["steps"]
    pairs = (
        (LAKE, "lake", "Lakehouse", "row_{}_datetime", PAIR),
        (LAKE, "lake", "Lakehouse", "row_{}_datetime", WINDOW_PAIR),
        (HOUSE, "house", "Warehouse", "Row {} datetime", PAIR),
    )

    for item, engine, item_type, audit, names in pairs:
        kept, twinned = names
        delete_datetime, update_datetime = (
            audit.format("delete"),
            audit.format("update"),
        )

        def table(step, name, engine=engine):
            return steps[step][engine]["tables"][name]

        def state(step, name, item_type=item_type):
            return steps[step]["catalogue"]["state"][f"{item_type}/{name}"]

        for step in STEPS:
            tracked, twin = table(step, kept), table(step, twinned)
            expected = _rows(STATES[step if step != "5" else "4"])
            where = (seen["position"], engine, kept, step)

            # The tracked Table's current rows are the twin's rows, and the
            # source's; its other rows are ended; the twin holds none.
            assert _current(tracked["rows"]) == expected, where
            assert sorted(row[:3] for row in twin["rows"]) == expected, where
            assert {row[6] for row in twin["rows"]} == {LIVE}, where
            assert_row_model(tracked["rows"], ended=ENDED[step])

            # Each load counts keys: the tracked Table's counts are its twin's.
            for name in names:
                node = _node(steps[step]["loaded"], item, name)
                recorded = state(step, name)
                if COUNTS[step] is None:
                    assert node["status"] == "failed", (where, name, node)
                    assert node["result"]["is_refusal"], (where, name, node)
                    assert recorded["result"] == "Failed", (where, name, recorded)
                else:
                    assert node["status"] == "succeeded", (where, name, node)
                    assert _counted(node) == COUNTS[step], (where, name, node)
                    assert recorded["result"] == "Succeeded", (where, name, recorded)
                    assert recorded["counts"] == COUNTS[step], (where, name, recorded)
            assert steps[step]["loaded"]["succeeded"] is (step != "5"), where

        # 1. Declared as tracked, keyed and clustered for it; the twin is neither.
        dictionary = steps["1"]["catalogue"]["dictionary"]
        assert dictionary[f"{item_type}/{kept}"] == [
            delete_datetime,
            True,
            f"OrderId, {update_datetime}",
        ]
        assert dictionary[f"{item_type}/{twinned}"] == [None, None, "OrderId"]
        assert table("1", kept)["clustering"] == [delete_datetime]
        assert table("1", twinned)["clustering"] == []
        first = table("1", kept)["rows"]
        assert len(first) == 30 and len({row[5] for row in first}) == 1

        # 2. One instant ends the replaced and the removed row and begins the
        # new ones. The changed key keeps its insert datetime.
        second = table("2", kept)["rows"]
        before, after = _of(second, CHANGED)
        (gone,) = _of(second, REMOVED)
        (added,) = _of(second, ADDED)
        instant = after[5]
        assert [before[2], after[2]] == [CHANGED * 10, 999]
        assert before[6] == gone[6] == added[4] == added[5] == instant
        assert after[4] == before[4] == first[0][5] < instant
        assert after[6] == added[6] == LIVE
        # A row the load did not touch is the row the first load wrote.
        assert _of(second, 1) == _of(first, 1)

        # 3. The key that returns begins again at the load's instant, behind
        # the row that ended.
        third = table("3", kept)["rows"]
        ended, returned = _of(third, REMOVED)
        assert ended == gone
        assert returned[4] == returned[5] > ended[6] and returned[6] == LIVE
        assert returned[:3] == [REMOVED, *STATES["3"][REMOVED]]
        assert returned[3] != ended[3]
        # The same load gives another key the amount that only an ended row
        # still holds. Where the amount is a unique key, the load is not
        # refused: the ended row holds nothing.
        gave_up, took = _of(third, RETAKES)
        amount = STATES["3"][RETAKES][1]
        assert [gave_up[2], took[2]] == [RETAKES * 10, amount]
        assert gave_up[6] == took[5] == returned[5] and took[6] == LIVE
        assert took[4] == gave_up[4] == first[0][5]
        assert [row for row in third if row[2] == amount and row is not took] == [
            before
        ]

        # 4. An unchanged load writes nothing, and moves the bookmark.
        # 5. A refused load writes nothing, and leaves the bookmark.
        # The tracked Table is compared whole: its rows, with every datetime
        # and identity value, and on a Lakehouse its commits.
        assert table("4", kept) == table("3", kept), engine
        assert table("5", kept) == table("4", kept), engine
        for name in names:
            assert table("4", name)["rows"] == table("3", name)["rows"], (engine, name)
            assert table("5", name)["rows"] == table("4", name)["rows"], (engine, name)
            assert state("4", name)["bookmark"] > state("3", name)["bookmark"]
            assert state("5", name)["bookmark"] == state("4", name)["bookmark"]

        # 6. The reload leaves one row a key, all from its own instant, and no
        # ended row. Its bookmark is the reload's.
        last = table("6", kept)["rows"]
        assert len(last) == 24 and {row[6] for row in last} == {LIVE}
        assert len({row[5] for row in last}) == 1 and last[0][5] > returned[5]
        for name in names:
            assert state("6", name)["bookmark"] > state("5", name)["bookmark"]

        # 7. Switched on with its data kept, the twin holds every row it held,
        # with every datetime and identity value, and keeps its Bookmark. It
        # is set to load, and recorded as the Table that was tracked all
        # along, which the Build leaves as it was. The Build does not touch
        # the twin: it is clustered, and keyed, by its next load.
        was, now = table("6", twinned), table(SWITCH, twinned)
        where = (seen["position"], engine, twinned, SWITCH)
        assert now["rows"] == was["rows"] and len(now["rows"]) == 24, where
        assert state(SWITCH, twinned)["bookmark"] == state("6", twinned)["bookmark"]
        assert state(SWITCH, twinned)["result"] == "Pending", state(SWITCH, twinned)
        dictionary = steps[SWITCH]["catalogue"]["dictionary"]
        tracked_rows = [delete_datetime, True, f"OrderId, {update_datetime}"]
        assert dictionary[f"{item_type}/{twinned}"] == tracked_rows
        assert dictionary[f"{item_type}/{kept}"] == tracked_rows
        assert now["clustering"] == [], (engine, twinned)
        assert table(SWITCH, kept) == table("6", kept), (engine, kept)
        assert state(SWITCH, kept) == state("6", kept), (engine, kept)

        # 8. Every Table is tracked. The twin's load first makes the table
        # match its rows in the key dictionary, and says so; the Table tracked
        # all along has nothing to repair.
        repair = "clustering, primary key" if engine == "house" else "clustering"
        twin_node = _node(steps[AFTER]["loaded"], item, twinned)
        kept_node = _node(steps[AFTER]["loaded"], item, kept)
        assert twin_node["result"]["repaired"] == repair, (engine, twin_node)
        assert twin_node["result"]["repair_error"] is None, (engine, twin_node)
        assert kept_node["result"]["repaired"] is None, (engine, kept_node)
        assert table(AFTER, twinned)["clustering"] == [delete_datetime], engine
        # One instant ends the row the twin's load replaces and the row it
        # removes, and begins the new ones. The ended rows are the rows its
        # untracked loads wrote, kept.
        for name in names:
            rows = table(AFTER, name)["rows"]
            where = (seen["position"], engine, name, AFTER)
            assert _current(rows) == _rows(STATES[AFTER]), where
            assert_row_model(rows, ended=ENDED[AFTER])
            node = _node(steps[AFTER]["loaded"], item, name)
            recorded = state(AFTER, name)
            assert node["status"] == "succeeded", (where, node)
            assert _counted(node) == COUNTS[AFTER], (where, node)
            assert recorded["result"] == "Succeeded", (where, recorded)
            assert recorded["counts"] == COUNTS[AFTER], (where, recorded)
            assert recorded["bookmark"] > state(SWITCH, name)["bookmark"], where
        held, rows = now["rows"], table(AFTER, twinned)["rows"]
        replaced, opened = _of(rows, CHANGED_AGAIN)
        (removed,) = _of(rows, REMOVED_AGAIN)
        (new,) = _of(rows, ADDED_AGAIN)
        instant = opened[5]
        assert replaced[6] == removed[6] == new[4] == new[5] == instant
        assert opened[6] == new[6] == LIVE
        assert [replaced[:6]] == [row[:6] for row in _of(held, CHANGED_AGAIN)]
        assert [removed[:6]] == [row[:6] for row in _of(held, REMOVED_AGAIN)]
        assert opened[:3] == [CHANGED_AGAIN, *STATES[AFTER][CHANGED_AGAIN]]
        assert opened[4] == replaced[4] < instant and opened[3] != replaced[3]
        # A row the load did not touch is the row the twin held untracked.
        assert _of(rows, 1) == _of(held, 1)

    assert steps[AFTER]["loaded"]["succeeded"] is True
    lake = {step: steps[step]["lake"] for step in (*STEPS, SWITCH, AFTER)}
    for step in STEPS:
        # A reader of the current rows holds what the twin holds.
        assert lake[step]["reader"] == _rows(STATES[step if step != "5" else "4"])
    # The reader loads again only at step 8, with the Table it reads.
    assert lake[SWITCH]["reader"] == lake["6"]["reader"]
    assert lake[AFTER]["reader"] == _rows(STATES[AFTER])

    def added(name, earlier, later):
        before = lake[earlier]["tables"][name]["operations"]
        after = lake[later]["tables"][name]["operations"]
        # The Delta history is kept: what follows is added to it.
        assert after[: len(before)] == before, (name, earlier, later)
        return after[len(before) :]

    # A Lakehouse load that ends and opens rows is one commit.
    for name, loads in (
        (TRACKED, (("1", "2"), ("2", "3"), (SWITCH, AFTER))),
        (WINDOW, (("1", "2"), ("2", "3"), (SWITCH, AFTER))),
    ):
        for earlier, later in loads:
            commits = added(name, earlier, later)
            assert commits[0] == "MERGE", (name, commits)
            assert set(commits[1:]) <= {"OPTIMIZE"}, (name, commits)
    # The Build that switches a Lakehouse twin on adds no commit. Its first
    # tracked load clusters it, then ends and opens rows in one commit.
    for name in TWINS:
        assert added(name, "6", SWITCH) == [], name
        commits = added(name, SWITCH, AFTER)
        assert commits[0] == "CLUSTER BY", (name, commits)
        assert commits.count("MERGE") == 1, (name, commits)
        assert set(commits) <= {"CLUSTER BY", "OPTIMIZE", "MERGE"}, (name, commits)

    # The Warehouse key is the primary key with the update datetime, which
    # tells one key's rows apart.
    house = steps["1"]["house"]["tables"]
    assert house[TRACKED]["key"] == ["OrderId", "Row update datetime"]
    assert house[TWIN]["key"] == ["OrderId"]
    for name in PAIR:
        assert steps["6"]["house"]["tables"][name]["key"] == house[name]["key"]
    # Switched on, the twin keeps its key through the Build and takes the
    # tracked key at its first tracked load.
    assert steps[SWITCH]["house"]["tables"][TWIN]["key"] == house[TWIN]["key"]
    assert steps[AFTER]["house"]["tables"][TWIN]["key"] == house[TRACKED]["key"]
    for step in (SWITCH, AFTER):
        assert steps[step]["house"]["tables"][TRACKED]["key"] == house[TRACKED]["key"]

    # 7. The Build that switches the twins on creates no Table, and has no
    # action that keys or clusters one.
    built = steps[SWITCH]["built"]
    actions = built["actions"]
    failed = {name: result for name, result in actions.items() if result[0] == "failed"}
    assert built["succeeded"] and not failed, failed
    assert not [
        name for name in actions if name.startswith(("key-", "cluster-", "object-"))
    ], sorted(actions)


def times(seen) -> dict:
    """The elapsed seconds of each Build and of each load."""

    return {"position": seen["position"], **seen["seconds"]}
