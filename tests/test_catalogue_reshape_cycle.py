"""A catalogue an older Weaver wrote: what Build does to its own tables.

    The catalogue table                         What Build does
    ──────────────────────────────────────────
    Written only by Build, document changed     its shape check copies it into
                                                the declared shape, rows kept
      and its shape already matches             compared, left alone
      a column the document dropped             left behind with the old table
    Registry, Installation, a runtime table     compared, never copied
    Document unchanged                          nothing planned

Every Build case drives the public ``weaver.build`` over one settled estate
(:mod:`support.build_lifecycle`), whose executors record each action and its
payload. What the script does in a Warehouse is Fabric's to prove
(``tests/fabric/test_catalogue_upgrade_boundary.py``).
"""

from __future__ import annotations

import copy

import pytest
from support.build_lifecycle import Lifecycle
from support.weaver_test import weaver_test
from test_cluster_by_property_cycle import TARGETS, WAREHOUSE, Table, work

from weaver.build_bundle.in_place import (
    SHAPE_ERROR,
    VERIFY_TABLE,
    reshaped,
    warehouse_shape_check,
)
from weaver.catalogue.builtin import BUILTIN_ITEM
from weaver.catalogue.tables import (
    CATALOGUE_TABLES,
    DICTIONARY_TABLES,
    FOLDER_DICTIONARY,
    INSTALLATION,
    REGISTRY,
    RUNTIME_TABLES,
    TABLE_DICTIONARY,
)
from weaver.declaration.repository import _catalogue_part

#: A Table whose data is kept and whose columns are declared, so a changed
#: document gives it a check of its own, which only compares.
VAULT = Table(WAREHOUSE, "Vault", protected=True)


def project(*, edited=False) -> dict[str, str]:
    files = {
        f"{item}/schemas/Sales.yml": "Schema ID: Sales\nDescription: Sales.\n"
        for item in TARGETS
    }
    files[VAULT.path] = f"""/*
Table ID: Sales.Vault

Description: {"Edited." if edited else "A table."}

Lineage: Inline.

Primary key: Id

Dependencies: []

Prohibit rebuild: true

Schema:
  Id: int
  Region: varchar(20)
*/
select cast(1 as int) as Id, cast(null as varchar(20)) as Region
"""
    return files


@pytest.fixture(scope="module")
def settled(tmp_path_factory):
    monkeypatch = pytest.MonkeyPatch()
    try:
        life = Lifecycle(
            tmp_path_factory.mktemp("settled") / "repo",
            project(),
            monkeypatch,
            targets=TARGETS,
        )
        first = life.build()
        assert first.error is None and first.result.succeeded, first.statuses
        life.load()
        assert life.build().result.succeeded
        assert not work(life.build())
        return copy.deepcopy((life.rows, life.physical, life.contents))
    finally:
        monkeypatch.undo()


@pytest.fixture
def life(settled, tmp_path, monkeypatch) -> Lifecycle:
    estate = Lifecycle(tmp_path / "repo", project(), monkeypatch, targets=TARGETS)
    estate.rows, estate.physical, estate.contents = copy.deepcopy(settled)
    return estate


def identity(table) -> str:
    return f"{BUILTIN_ITEM}/_.{table.name}"


def check(table) -> str:
    return f"verify-{BUILTIN_ITEM}--_.{table.name}".replace("/", "--")


def written_by_an_older_weaver(life, *tables) -> None:
    """Each table as an older Weaver certified it: under another document."""

    for table in tables:
        life.registered(identity(table))["signature"] = "older"


def script(step, table) -> str:
    return step.payloads[check(table)].decode()


def actions(step) -> dict:
    return {action.id: action for action in work(step)}


@weaver_test()
def test_a_dictionary_whose_document_changed_is_reshaped_by_its_check(life):
    written_by_an_older_weaver(life, TABLE_DICTIONARY)
    rows = copy.deepcopy(life.table_rows(TABLE_DICTIONARY.name))

    step = life.build()

    assert step.error is None and step.result.succeeded, step.statuses
    planned = actions(step)
    assert planned[check(TABLE_DICTIONARY)].kind == VERIFY_TABLE
    sql = script(step, TABLE_DICTIONARY)
    # The copy and the swap, in one transaction, with the key added again.
    assert "begin transaction;" in sql and "commit transaction;" in sql
    assert "exec sp_rename N'[_].[TableDictionary]', N'weaver_replaced_" in sql
    assert ", N'TableDictionary';" in sql
    assert "add constraint [PK_TableDictionary] primary key nonclustered" in sql
    # Nothing drops or creates the table, and every installation's rows stay.
    assert identity(TABLE_DICTIONARY) not in step.dropped | step.created
    assert life.table_rows(TABLE_DICTIONARY.name) == rows
    assert life.registered(identity(TABLE_DICTIONARY))["signature"] != "older"
    # No other action adds a column.
    for action_id, payload in step.payloads.items():
        if action_id != check(TABLE_DICTIONARY) and payload:
            assert b"ALTER TABLE [_].[TableDictionary] ADD" not in payload


@weaver_test()
def test_a_dry_run_names_none_of_the_catalogues_own_tables(life):
    """The catalogue's upgrade is Weaver's work, not a change to the project."""

    written_by_an_older_weaver(life, TABLE_DICTIONARY, FOLDER_DICTIONARY)

    text = str(life.build(dry_run=True).result)

    assert "No changes to the project's objects." in text, text
    assert "_weaver" not in text and "Keep" not in text, text
    for table in CATALOGUE_TABLES:
        assert f"_.{table.name}" not in text, text
    step = life.build()
    assert step.error is None and step.result.succeeded, step.statuses
    assert {check(TABLE_DICTIONARY), check(FOLDER_DICTIONARY)} <= set(actions(step))


@weaver_test()
def test_every_other_action_waits_for_the_reshape(life):
    written_by_an_older_weaver(life, TABLE_DICTIONARY)

    step = life.build()

    reshape = check(TABLE_DICTIONARY)
    order = step.calls
    assert order[0] == reshape, order


@weaver_test()
def test_a_reshape_waits_for_every_check_that_only_compares(life):
    written_by_an_older_weaver(life, TABLE_DICTIONARY)
    life.files.update(project(edited=True))
    life._write()

    step = life.build()

    assert step.error is None and step.result.succeeded, step.statuses
    compared = f"verify-{VAULT.slug}"
    planned = actions(step)
    assert compared in planned[check(TABLE_DICTIONARY)].depends_on
    assert "sp_rename" not in step.payloads[compared].decode()


@weaver_test()
def test_a_refused_comparison_leaves_the_catalogue_as_it_was(life):
    written_by_an_older_weaver(life, TABLE_DICTIONARY)
    life.files.update(project(edited=True))
    life._write()
    compared = f"verify-{VAULT.slug}"

    step = life.build(fail=lambda action_id: action_id == compared)

    assert not step.result.succeeded
    assert check(TABLE_DICTIONARY) not in step.calls
    assert step.calls == [compared]
    assert life.registered(identity(TABLE_DICTIONARY))["signature"] == "older"


@weaver_test()
def test_registry_and_installation_are_compared_and_never_copied(life):
    written_by_an_older_weaver(life, REGISTRY, INSTALLATION)

    step = life.build()

    for table in (REGISTRY, INSTALLATION):
        sql = script(step, table)
        assert f"throw {SHAPE_ERROR}" in sql
        assert "sp_rename" not in sql and "insert into" not in sql


@weaver_test()
def test_a_legacy_installation_table_is_upgraded_without_a_check(life, monkeypatch):
    """A catalogue from before ``_.Installation`` held its identity columns."""

    written_by_an_older_weaver(life, INSTALLATION)
    rows = [dict(row) for row in life.table_rows(INSTALLATION.name)]
    identity_columns = {"Workspace name", "Workspace GUID", "Target item GUID"}
    legacy = {
        "columns": {
            column.public_name: "NO" if column.not_null else "YES"
            for column in INSTALLATION.columns
            if column.public_name not in identity_columns
        },
        "rows": rows,
        "resolved": rows,
    }
    read = life.catalogue

    def older():
        catalogue = read()
        catalogue.installation_upgrade = legacy
        return catalogue

    monkeypatch.setattr(life, "catalogue", older)

    step = life.build()

    assert step.error is None and step.result.succeeded, step.statuses
    planned = actions(step)
    # Its own step replaces the table, so no check stands in front of it.
    assert check(INSTALLATION) not in planned
    upgrade = step.payloads["upgrade-catalogue"].decode()
    assert "[_].[Installation_identity_stage]" in upgrade


@weaver_test()
def test_a_dictionarys_changed_key_or_not_null_list_is_not_refused(life):
    """The planning refusal is for a user's Table; the copy carries these."""

    written_by_an_older_weaver(life, TABLE_DICTIONARY)
    recorded = next(
        row
        for row in life.table_rows(TABLE_DICTIONARY.name)
        if (row["item_name"], row["object_name"]) == ("_weaver", TABLE_DICTIONARY.name)
    )
    recorded["not_null_columns"] = "Retired"

    step = life.build()

    assert step.error is None and step.result.succeeded, step.statuses
    assert check(TABLE_DICTIONARY) in actions(step)


@weaver_test()
def test_an_unchanged_catalogue_is_not_checked(life):
    assert not work(life.build())


@weaver_test()
def test_the_tables_only_a_build_writes_are_the_ones_reshaped():
    part = _catalogue_part()
    declared = {identity.object_id.object for identity in part.documents}
    copied = {
        identity.object_id.object for identity in part.documents if reshaped(identity)
    }
    assert copied == {table.name for table in DICTIONARY_TABLES} & declared
    kept_strict = {REGISTRY.name, INSTALLATION.name} | {
        table.name for table in RUNTIME_TABLES
    }
    assert not copied & kept_strict
    assert copied | kept_strict >= declared
    assert {table.name for table in CATALOGUE_TABLES} >= copied


@weaver_test()
def test_a_user_table_named_like_a_dictionary_is_not_reshaped(life):
    from weaver.declaration.metadata import ObjectId
    from weaver.declaration.model import WeaverDocumentId, WeaverItemId

    other = WeaverDocumentId(
        WeaverItemId("Warehouse", "Reporting"), ObjectId("_", "TableDictionary")
    )
    assert not reshaped(other)


@weaver_test()
def test_the_reshape_copies_the_columns_both_shapes_hold():
    part = _catalogue_part()
    source = next(
        source
        for identity, source in part.documents.items()
        if identity.object_id.object == TABLE_DICTIONARY.name
    )
    sql = warehouse_shape_check(source, reshape=True)
    plain = warehouse_shape_check(source)

    # Columns are matched by name, so a column the document dropped is left
    # behind with the old table and a new one starts null.
    shared = sql[sql.index("select @weaver_shared") : sql.index("begin transaction;")]
    assert "i.name = w.name" in shared
    assert "N' (' + @weaver_shared + N') select ' + @weaver_shared" in shared
    # With no column in common no row could be kept: the difference stands,
    # and the script throws as a comparison does.
    assert "if @weaver_shape_error is not null and @weaver_shared is not null" in sql
    assert sql.index("set @weaver_shape_error = null;") < sql.index(
        f"throw {SHAPE_ERROR}"
    )
    assert "shares no column with this Weaver version" in sql
    assert "sp_rename" not in plain and "begin transaction" not in plain
    # Each statement in the transaction is its own batch, so catch sees it fail.
    inside = sql[sql.index("begin transaction;") : sql.index("commit transaction;")]
    statements = [line.strip() for line in inside.splitlines()[1:] if line.strip()]
    assert all(
        line.startswith(("exec sys.sp_executesql", "exec sp_rename"))
        for line in statements
    )
    # A failed swap removes the table it created.
    assert "rollback transaction;" in sql
