"""What ``no_rebuild``, ``no_impact``, ``rebuild`` and Prohibit rebuild do in Fabric.

The rules are AGENTS.md's, Build selection. One Lakehouse Table and one
Warehouse table, each with a reader, are built and loaded; the Lakehouse Table
also has a Prohibit rebuild reader, ``InPlace.Guarded``, and the Warehouse
table's reader is a View. Then, in sequence:

.. code-block:: text

    kept        both tables change only their comparison key under no_rebuild
                and no_impact, and the View its query under no_impact: rows,
                Delta history and the Warehouse table stay, both tables are
                set to load with their Bookmarks, the View, which stores
                nothing, is recreated with its new query, every build date is
                kept, the procedure and module are the new ones, the readers
                are untouched, the next Build is a no-op, and a load compares
                by the new key
    one refused the Lakehouse Table changes a column's type and the Warehouse
                table only its comparison key, both kept: the Lakehouse check
                refuses, and the Warehouse procedure, the catalogue and the
                Registry stay as they were, because every action waits for
                every check
    refused     both change a declared column's type, kept: Fabric's shape
                check refuses before any work, naming the column, and nothing
                changes
    kind        the Warehouse table is declared a View under no_impact: its
                Registry row records a Table, so the Build is refused before
                any work, and nothing changes
    both        both are named in rebuild and no_impact: each is rebuilt and
                emptied, keeps its build date, and its readers are not touched
    reached     the Lakehouse Table is named in rebuild: Guarded, which it
                reaches, keeps its rows and Delta history, goes Pending with
                its Bookmark, and its build date moves

The fast tests (``tests/test_build_directive_spec_primitive.py`` and the
lifecycle cycles) prove what Weaver decides; this proves what Fabric does
with it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from support.weaver_test import weaver_test

import weaver
from weaver.targets import ItemRef, WarehouseTarget

SCHEMA = "InPlace"
LAKE = "Lakehouse/InPlaceLake"
HOUSE = "Warehouse/InPlaceHouse"
SOURCE = "InPlaceSource"
CUT = r"InPlace\.(Lake|House|HouseReader)"
BOTH = r"InPlace\.(Lake|House)"
#: The ilovegov deploy: the tables keep their data, and no change goes further.
KEEP = {"no_rebuild": [BOTH], "no_impact": [CUT]}


def _lake(*, exclusions=False, amount="bigint", described="Rows kept in place."):
    excluded = "Comparison exclusions: Note\n\n" if exclusions else ""
    return f'''"""
Table ID: {SCHEMA}.Lake

Description: {described}

Lineage: The source in dbo.

Dependencies: []

Primary key: Id

{excluded}Schema:
  Id: string
  Amount: {amount}
  Note: string
"""

from weaver import Table


class {SCHEMA}__Lake(Table):
    def read(self):
        rows = self.spark.table(self.lakehouse.qualify("dbo", "{SOURCE}"))
        return rows.selectExpr("Id", "cast(Amount as {amount}) as Amount", "Note")
'''


def _lake_reader():
    return f'''"""
Table ID: {SCHEMA}.LakeReader

Description: What reads the in-place Table.

Lineage: $InPlace.Lake

Dependencies:
  - {SCHEMA}.Lake

Primary key: Id

Schema:
  Id: string
"""

from weaver import Table


class {SCHEMA}__LakeReader(Table):
    def read(self):
        rows = self.spark.table(self.lakehouse.qualify("{SCHEMA}", "Lake"))
        return rows.select("Id")
'''


def _house(*, exclusions=False, amount="bigint", described="Rows kept in place."):
    excluded = "Comparison exclusions: Note\n\n" if exclusions else ""
    return f"""/*
Table ID: {SCHEMA}.House

Description: {described}

Lineage: The source in dbo.

Dependencies: []

Primary key: Id

{excluded}Schema:
  Id: varchar(16)
  Amount: {amount}
  Note: varchar(64)
*/
select cast(Id as varchar(16)) as Id
     , cast(Amount as {amount}) as Amount
     , cast(Note as varchar(64)) as Note
  from [dbo].[{SOURCE}]
"""


def _house_as_view():
    """The same query, declared now as a View of the same name."""

    return f"""/*
View ID: {SCHEMA}.House

Description: Declared now as a view.

Lineage: The source in dbo.

Dependencies: []
*/
select cast(Id as varchar(16)) as Id
     , cast(Amount as bigint) as Amount
     , cast(Note as varchar(64)) as Note
  from [dbo].[{SOURCE}]
"""


def _house_reader(*, revised=False):
    column = ", Amount" if revised else ""
    return f"""/*
View ID: {SCHEMA}.HouseReader

Description: What reads the in-place table.

Lineage: $InPlace.House

Dependencies:
  - {SCHEMA}.House
*/
select Id{column} from {SCHEMA}.House
"""


def _guarded():
    return f'''"""
Table ID: {SCHEMA}.Guarded

Description: Rows a rebuild would lose, read from the in-place Table.

Lineage: $InPlace.Lake

Dependencies:
  - {SCHEMA}.Lake

Primary key: Id

Prohibit rebuild: true

Schema:
  Id: string
"""

from weaver import Table


class {SCHEMA}__Guarded(Table):
    def read(self):
        rows = self.spark.table(self.lakehouse.qualify("{SCHEMA}", "Lake"))
        return rows.select("Id")
'''


def write_repository(
    root: Path, *, house_only=None, house_view=False, view_revised=False, **options
) -> Path:
    """Write both items; ``house_only`` overrides ``options`` for the Warehouse
    table, ``house_view`` declares it a View instead, and ``view_revised``
    changes its reader View's query."""

    lake_options = dict(options)
    for kind, item in (("Lakehouse", LAKE), ("Warehouse", HOUSE)):
        schema = root / kind / item.split("/")[1] / "schemas" / f"{SCHEMA}.yml"
        schema.parent.mkdir(parents=True, exist_ok=True)
        schema.write_text(
            f"Schema ID: {SCHEMA}\nDescription: Tables kept in place.\n",
            encoding="utf-8",
        )
    tables = root / "Lakehouse" / LAKE.split("/")[1] / "Tables"
    tables.mkdir(parents=True, exist_ok=True)
    (tables / f"{SCHEMA}__Lake.py").write_text(_lake(**lake_options), "utf-8")
    (tables / f"{SCHEMA}__LakeReader.py").write_text(_lake_reader(), "utf-8")
    (tables / f"{SCHEMA}__Guarded.py").write_text(_guarded(), "utf-8")
    house = root / "Warehouse" / HOUSE.split("/")[1]
    house_options = {**options, **(house_only or {})}
    if house_options.get("amount") == "string":
        house_options["amount"] = "varchar(32)"
    house_text = _house_as_view() if house_view else _house(**house_options)
    (house / f"{SCHEMA}.House.sql").write_text(house_text, "utf-8")
    (house / f"{SCHEMA}.HouseReader.sql").write_text(
        _house_reader(revised=view_revised), "utf-8"
    )
    return root


class Estate:
    def __init__(self, *, session, livy, workspace, lakehouse, warehouse, catalogue):
        self.session = session
        self.livy = livy
        self.lakehouse = lakehouse
        self.warehouse = warehouse
        self.catalogue = catalogue
        self.items = [
            f"{LAKE}=Lakehouse/{lakehouse}",
            f"{HOUSE}=Warehouse/{warehouse.item.name}",
        ]
        self.dbo = f"`{workspace.workspace}`.`{lakehouse}`.`dbo`"
        self.table = f"`{workspace.workspace}`.`{lakehouse}`.`{SCHEMA}`.`Lake`"
        self.guarded = f"`{workspace.workspace}`.`{lakehouse}`.`{SCHEMA}`.`Guarded`"

    def seed(self, rows) -> None:
        """Replace both engines' source with ``(Id, Amount, Note)`` rows."""

        values = ", ".join(f"('{i}', {a}, '{n}')" for i, a, n in rows)
        self.livy.run(
            f"spark.sql('CREATE SCHEMA IF NOT EXISTS {self.dbo}')\n"
            f"spark.sql('''CREATE OR REPLACE TABLE {self.dbo}.`{SOURCE}` USING delta "
            f"AS SELECT * FROM VALUES {values} AS t(Id, Amount, Note)''')\n"
            "emit({'seeded': True})\n"
        )
        self.warehouse.executor.execute_script(
            f"drop table if exists [dbo].[{SOURCE}];\n"
            f"create table [dbo].[{SOURCE}] (Id varchar(16), Amount bigint, "
            "Note varchar(64));\n"
            f"insert into [dbo].[{SOURCE}] values {values};\n"
        )

    def build(self, root: Path, **options):
        return weaver.build(
            str(root), items=self.items, session=self.session, **options
        )

    def load(self):
        report = weaver.load([LAKE, HOUSE], session=self.session)
        assert report.succeeded, report
        return report

    def observe(self) -> dict:
        """Everything a case compares, at one moment."""

        lake = self.livy.run(
            f"rows = spark.sql('SELECT Id, Amount, Note FROM {self.table}').collect()\n"
            f"history = spark.sql('DESCRIBE HISTORY {self.table}').collect()\n"
            f"kept = spark.sql('SELECT Id FROM {self.guarded}').collect()\n"
            f"kept_history = spark.sql('DESCRIBE HISTORY {self.guarded}').collect()\n"
            "emit({'rows': sorted([list(r) for r in rows]),\n"
            "      'history': sorted([[r['version'], r['operation']] "
            "for r in history]),\n"
            "      'kept': sorted([r['Id'] for r in kept]),\n"
            "      'kept_history': sorted([[r['version'], r['operation']] "
            "for r in kept_history])})\n"
        ).payload
        executor = self.warehouse.executor
        house_rows = executor.query(
            f"select Id, Amount, Note from [{SCHEMA}].[House] order by Id"
        )
        house_object = executor.query(
            "select object_id, convert(varchar(30), create_date, 126) as created "
            f"from sys.tables where object_id = object_id('[{SCHEMA}].[House]')"
        )
        view = executor.query(
            "select v.object_id, convert(varchar(30), v.create_date, 126) as created"
            ", m.definition from sys.views as v join sys.sql_modules as m "
            "on m.object_id = v.object_id "
            f"where v.object_id = object_id('[{SCHEMA}].[HouseReader]')"
        )
        procedure = executor.query(
            "select m.definition from sys.sql_modules as m "
            f"where m.[object_id] = object_id('[_].[Load {SCHEMA}.House]')"
        )
        dictionary = self.session.query_tsql(
            "select * from [_].[TableDictionary] where [Item name] in (?, ?)",
            target=WarehouseTarget(ItemRef(self.catalogue)),
            parameters=[LAKE.split("/")[1], HOUSE.split("/")[1]],
        )
        registry = self.session.query_tsql(
            "select [Item name] as item, [Schema name] as s, [Object name] as o, "
            "[Object role] as role, [Signature] as signature, "
            "convert(varchar(30), [Build datetime], 126) as built "
            "from [_].[Registry] where [Item name] in (?, ?)",
            target=WarehouseTarget(ItemRef(self.catalogue)),
            parameters=[LAKE.split("/")[1], HOUSE.split("/")[1]],
        )
        state = self.session.query_tsql(
            "select s.[Item name] as item, s.[Object name] as o, "
            "s.[Result] as result, "
            "convert(varchar(30), b.[Bookmark datetime], 126) as bookmark "
            "from [_].[LoadStatus] as s left join [_].[Bookmark] as b "
            "on b.[Item name] = s.[Item name] and b.[Schema name] = s.[Schema name] "
            "and b.[Object name] = s.[Object name] "
            "where s.[Item name] in (?, ?) "
            "and s.[Object name] in (N'Lake', N'House', N'Guarded')",
            target=WarehouseTarget(ItemRef(self.catalogue)),
            parameters=[LAKE.split("/")[1], HOUSE.split("/")[1]],
        )
        states = {
            (row["item"], row["o"]): (row["result"], row["bookmark"]) for row in state
        }
        return {
            "lake_rows": [tuple(row) for row in lake["rows"]],
            "lake_history": [tuple(entry) for entry in lake["history"]],
            "house_rows": [(r["Id"], r["Amount"], r["Note"]) for r in house_rows],
            "house_object": tuple(house_object[0].values()) if house_object else None,
            "view": tuple(view[0].values()) if view else None,
            "kept_rows": list(lake["kept"]),
            "kept_history": [tuple(entry) for entry in lake["kept_history"]],
            "kept_state": states.get((LAKE.split("/")[1], "Guarded")),
            "states": states,
            "procedure": procedure[0]["definition"] if procedure else None,
            "dictionary": sorted(
                tuple(sorted((k, str(v)) for k, v in row.items())) for row in dictionary
            ),
            "registry": {
                (row["item"], row["s"], row["o"]): (row["signature"], row["built"])
                for row in registry
            },
        }


def _key(item, name):
    """A Registry key: a Lakehouse stores its area with the schema."""

    schema = f"Tables/{SCHEMA}" if item == LAKE else SCHEMA
    return (item.split("/")[1], schema, name)


def _registered(seen, item, name):
    """The Registry rows of ``name`` in ``item``, the object and its artefacts."""

    return {
        key: value
        for key, value in seen["registry"].items()
        if key[0] == item.split("/")[1] and name in f"{key[1]}.{key[2]}"
    }


ROWS = [("a", 1, "first"), ("b", 2, "second"), ("c", 3, "third")]
#: ``a`` differs only in Note, which the new key excludes; ``b`` in Amount.
CHANGED = [("a", 1, "renamed"), ("b", 20, "second"), ("c", 3, "third")]
#: After the re-signing load, ``a`` again differs only in Note and ``b`` in Amount.
AGAIN = [("a", 1, "again"), ("b", 21, "second"), ("c", 3, "third")]


@pytest.fixture(scope="module")
def journey(
    tmp_path_factory,
    weaver_session,
    livy_session,
    fabric_workspace,
    fabric_catalogue,
    fabric_target_lakehouse,
    fabric_empty_lakehouse,
    fabric_lakehouse_cleanup,
    clean_disposable_warehouse,
    fabric_initialise_catalogue,
):
    fabric_lakehouse_cleanup(fabric_target_lakehouse.name)
    fabric_empty_lakehouse(fabric_target_lakehouse.name)
    fabric_initialise_catalogue()
    estate = Estate(
        session=weaver_session,
        livy=livy_session,
        workspace=fabric_workspace,
        lakehouse=fabric_target_lakehouse.name,
        warehouse=clean_disposable_warehouse,
        catalogue=fabric_catalogue.name,
    )
    root = tmp_path_factory.mktemp("in-place")
    estate.seed(ROWS)
    write_repository(root)
    first = estate.build(root)
    assert first.succeeded, first
    estate.load()
    found = {"settled": estate.observe()}

    # Kept: only the comparison key changes, and the View's query.
    write_repository(root, exclusions=True, view_revised=True)
    found["preview"] = estate.build(root, dry_run=True, **KEEP)
    found["in_place_build"] = estate.build(root, **KEEP)
    found["in_place"] = estate.observe()
    found["next"] = estate.build(root, dry_run=True)
    estate.seed(CHANGED)
    found["resign"] = estate.load()
    found["resigned"] = estate.observe()
    estate.seed(AGAIN)
    found["load"] = estate.load()
    found["loaded"] = estate.observe()

    # One refused: the Lakehouse Table's type changes, the Warehouse table's
    # comparison key alone does.
    write_repository(
        root,
        exclusions=True,
        view_revised=True,
        amount="string",
        house_only={"exclusions": False, "amount": "bigint"},
    )
    try:
        found["one_refused_build"] = estate.build(root, **KEEP)
        found["one_refused_error"] = None
    except Exception as error:  # noqa: BLE001 - the test reads it
        found["one_refused_build"] = None
        found["one_refused_error"] = error
    found["one_refused"] = estate.observe()

    # Refused: a column's type changes.
    write_repository(root, exclusions=True, view_revised=True, amount="string")
    try:
        found["refused_build"] = estate.build(root, **KEEP)
        found["refused_error"] = None
    except Exception as error:  # noqa: BLE001 - the test reads it
        found["refused_build"] = None
        found["refused_error"] = error
    found["refused"] = estate.observe()

    # Kind: the Warehouse table is declared a View; its Registry row records a
    # Table, so no_impact is refused before any work.
    write_repository(root, exclusions=True, view_revised=True, house_view=True)
    try:
        found["kind_build"] = estate.build(root, **KEEP)
        found["kind_error"] = None
    except Exception as error:  # noqa: BLE001 - the test reads it
        found["kind_build"] = None
        found["kind_error"] = error
    found["kind"] = estate.observe()

    # Both: rebuilt alone, readers untouched.
    write_repository(
        root, exclusions=True, view_revised=True, described="Rebuilt alone."
    )
    found["both_build"] = estate.build(root, rebuild=[BOTH], no_impact=[BOTH])
    found["both"] = estate.observe()

    # Reached: the Lakehouse Table is rebuilt, and impact reaches Guarded.
    found["kept_build"] = estate.build(root, rebuild=[r"InPlace\.Lake"])
    found["kept"] = estate.observe()
    return found


@weaver_test(integration=True)
def test_the_dry_run_says_kept_and_drops_nothing(journey):
    preview = journey["preview"]
    effects = {e.name: e for e in preview.preview.effects}
    for name in ("InPlace.Lake", "InPlace.House", "InPlace.HouseReader"):
        assert "readers not impacted, by --no-impact" in effects[name].reason
    for name in ("InPlace.Lake", "InPlace.House"):
        assert effects[name].consequence == "kept", effects[name]
        assert "--no-rebuild" in effects[name].detail, effects[name]
    assert not any(e.consequence == "dropped_data" for e in preview.preview.effects)


@weaver_test(integration=True)
def test_kept_tables_are_set_to_load_with_their_bookmarks_and_dates(journey):
    """The ilovegov deploy: rows kept, set to load, Bookmark and date kept."""

    before, after = journey["settled"], journey["in_place"]
    for item, name in ((LAKE, "Lake"), (HOUSE, "House")):
        state = (item.split("/")[1], name)
        assert before["states"][state][0].casefold() == "succeeded", before
        assert after["states"][state][0].casefold() == "pending", after["states"]
        assert after["states"][state][1] == before["states"][state][1], name
        key = _key(item, name)
        assert after["registry"][key][1] == before["registry"][key][1], name
        assert after["registry"][key][0] != before["registry"][key][0], name
    assert after["lake_rows"] == before["lake_rows"] and len(before["lake_rows"]) == 3
    assert after["lake_history"] == before["lake_history"], "the Delta Table changed"


@weaver_test(integration=True)
def test_in_place_keeps_rows_history_and_the_warehouse_object(journey):
    before, after = journey["settled"], journey["in_place"]
    assert journey["in_place_build"].succeeded, journey["in_place_build"]
    assert after["lake_rows"] == before["lake_rows"] and len(before["lake_rows"]) == 3
    assert after["house_rows"] == before["house_rows"]
    assert after["lake_history"] == before["lake_history"], "the Delta Table changed"
    assert after["house_object"] == before["house_object"], "the table was recreated"


@weaver_test(integration=True)
def test_in_place_rebuilds_the_view_and_keeps_every_build_date(journey):
    """The View stores nothing, so its new query is applied; its date stays."""

    before, after = journey["settled"], journey["in_place"]
    assert after["view"] != before["view"], "the View was not recreated"
    assert "Amount" in after["view"][2]
    for item, name in ((LAKE, "Lake"), (HOUSE, "House"), (HOUSE, "HouseReader")):
        key = _key(item, name)
        assert after["registry"][key][1] == before["registry"][key][1], name
    key = _key(HOUSE, "HouseReader")
    assert after["registry"][key][0] != before["registry"][key][0]


@weaver_test(integration=True)
def test_in_place_deploys_the_new_procedure_and_module(journey):
    before, after = journey["settled"], journey["in_place"]
    assert after["procedure"] != before["procedure"]
    # The Lakehouse module is deployed as a file named for the document's path.
    for item, names in (
        (LAKE, (f"{SCHEMA}.Lake", f"{SCHEMA}__Lake.py")),
        (HOUSE, (f"{SCHEMA}.House",)),
    ):
        old = {k: v for n in names for k, v in _registered(before, item, n).items()}
        new = {k: v for n in names for k, v in _registered(after, item, n).items()}
        changed = {key for key in new if new[key][0] != old.get(key, (None,))[0]}
        assert len(changed) >= 2, (item, old, new)  # the object and its artefact


@weaver_test(integration=True)
def test_in_place_leaves_the_readers_alone(journey):
    before, after = journey["settled"], journey["in_place"]
    for item, name in ((LAKE, "LakeReader"), (LAKE, "Guarded")):
        assert _registered(after, item, name) == _registered(before, item, name)
    assert after["kept_rows"] == before["kept_rows"]


@weaver_test(integration=True)
def test_the_next_build_is_a_no_op(journey):
    selection = journey["next"].selection
    assert not selection.selected_for_build, selection.selected_for_build
    assert not selection.selected_for_drop


def _loaded(report):
    return {
        node.logical_id.rsplit("/", 1)[-1]: node.result
        for node in report.nodes
        if node.logical_id.endswith(("InPlace.Lake", "InPlace.House"))
    }


@weaver_test(integration=True)
def test_the_first_load_re_signs_every_row_once(journey):
    """Stored row signatures were taken over the old comparison columns.

    So the first load after the change finds every signature different and
    rewrites each row once, from staging, under the new signature. This is the
    cost of changing a comparison key in place; the Build does not re-sign.
    """

    results = _loaded(journey["resign"])
    assert len(results) == 2, results
    for name, result in results.items():
        assert (result.rows_inserted, result.rows_updated) == (0, 3), (name, result)
    loaded = journey["resigned"]
    for rows in (loaded["lake_rows"], loaded["house_rows"]):
        by_id = {row[0]: row for row in rows}
        assert by_id["a"][2] == "renamed" and by_id["b"][1] == 20


@weaver_test(integration=True)
def test_a_load_compares_by_the_new_key(journey):
    results = _loaded(journey["load"])
    assert len(results) == 2, results
    for name, result in results.items():
        assert (result.rows_inserted, result.rows_updated) == (0, 1), (name, result)
    loaded = journey["loaded"]
    lake = {row[0]: row for row in loaded["lake_rows"]}
    house = {row[0]: row for row in loaded["house_rows"]}
    assert lake["a"][2] == house["a"][2] == "renamed"  # Note alone is not compared
    assert lake["b"][1] == house["b"][1] == 21


@weaver_test(integration=True)
def test_one_refused_check_leaves_the_other_tables_procedure_alone(journey):
    """The Warehouse table's own check passes, but its new procedure waits for
    every check, so the Lakehouse refusal leaves it, the catalogue and the
    Registry as they were."""

    build, error = journey["one_refused_build"], journey["one_refused_error"]
    message = str(error) if error is not None else repr(build)
    assert error is not None or not build.succeeded
    assert "cannot keep its data" in message and "Amount" in message, message
    before, after = journey["loaded"], journey["one_refused"]
    assert after["procedure"] == before["procedure"]
    assert after["dictionary"] == before["dictionary"]
    assert after["registry"] == before["registry"]
    assert after == before


@weaver_test(integration=True)
def test_a_shape_change_is_refused_and_changes_nothing(journey):
    build, error = journey["refused_build"], journey["refused_error"]
    message = str(error) if error is not None else repr(build)
    assert error is not None or not build.succeeded
    assert "cannot keep its data" in message, message
    before, after = journey["loaded"], journey["refused"]
    assert after == before


@weaver_test(integration=True)
def test_a_registry_row_that_disagrees_with_the_declared_kind_is_refused(journey):
    """The Warehouse table's Registry row records a Table and its document now
    declares a View: no_impact is refused before any work, and nothing
    changes, the table's rows and object included."""

    build, error = journey["kind_build"], journey["kind_error"]
    message = str(error) if error is not None else repr(build)
    assert error is not None or not build.succeeded
    assert "registry type and declared type mismatch, cannot use no-impact" in message
    assert f"{SCHEMA}.House" in message, message
    assert "the Registry records a Table (Data)" in message, message
    assert "the document declares a View (Data)" in message, message
    assert "use rebuild" in message, message
    before, after = journey["refused"], journey["kind"]
    assert after == before


@weaver_test(integration=True)
def test_both_rebuilds_alone_keeps_the_date_and_leaves_the_readers(journey):
    build = journey["both_build"]
    assert build.succeeded, build
    before, after = journey["kind"], journey["both"]
    assert after["lake_rows"] == [] and after["house_rows"] == []
    assert after["house_object"] != before["house_object"]
    for item, name in ((LAKE, "Lake"), (HOUSE, "House")):
        key = _key(item, name)
        assert after["registry"][key][1] == before["registry"][key][1], name
    for item, name in ((LAKE, "LakeReader"), (LAKE, "Guarded"), (HOUSE, "HouseReader")):
        assert _registered(after, item, name) == _registered(before, item, name)
    assert after["view"] == before["view"]
    assert after["kept_rows"] == before["kept_rows"]


@weaver_test(integration=True)
def test_a_reached_prohibit_rebuild_table_keeps_its_rows_and_goes_pending(journey):
    """R5: never touched, set to load with its Bookmark, its date moved (R3a)."""

    build = journey["kept_build"]
    assert build.succeeded, build
    before, after = journey["both"], journey["kept"]
    assert before["kept_rows"] == ["a", "b", "c"]
    assert after["kept_rows"] == before["kept_rows"]
    assert after["kept_history"] == before["kept_history"], "Guarded was rewritten"
    assert after["kept_state"][0] == "Pending"
    assert after["kept_state"][1] == before["kept_state"][1], "the Bookmark moved"
    key = _key(LAKE, "Guarded")
    assert after["registry"][key][1] != before["registry"][key][1]
