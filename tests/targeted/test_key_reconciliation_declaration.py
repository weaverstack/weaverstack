"""Key reconciliation at load, as far as it is decided before anything runs.

A Warehouse item carries ``_.[Reconcile keys]`` and a ``_.KeyDictionary`` view,
and every generated load procedure calls the first before it does anything
else. What the procedure then does to a table is proved in Fabric, where a
Warehouse answers.
"""

from __future__ import annotations

import re

import pytest
from factories import lakehouse_table, single_document_repository, warehouse_table
from support.weaver_test import weaver_test

from weaver.build_bundle.prune import _FIXED_PROCEDURES
from weaver.catalogue.borrow import surface_view_statements
from weaver.catalogue.tables import (
    INSTALLATION,
    KEY_DICTIONARY,
    KEY_PRIMARY,
    KEY_TYPE_VOCABULARY,
)
from weaver.declaration.tsql_ddl import _pk_constraint_name
from weaver.fragments import standard_fragment

WAREHOUSE_ITEM = "Warehouse/Reporting"
LAKEHOUSE_ITEM = "Lakehouse/Sales"
PROCEDURE = "programmables/_.Reconcile keys.sql"

#: The call as the installer's nested string spells it: a load procedure is
#: built inside a string literal, so each quote is doubled.
CALL = (
    "exec [_].[Reconcile keys]\n"
    "        @object_name = N''DWG.Customer''\n"
    "      , @item_name = N''Reporting''\n"
    "      , @repaired = @weaver_repaired output\n"
    "      , @repair_error = @weaver_repair_error output;"
)


def _warehouse(tmp_path, document: str, name: str = "DWG.Customer"):
    repository = single_document_repository(
        tmp_path / "repo", item=WAREHOUSE_ITEM, documents={f"{name}.sql": document}
    )
    return repository, repository[WAREHOUSE_ITEM]


def _load_text(item) -> str:
    return next(each.text for each in item.programmables if each.role == "load")


def _procedure_text() -> str:
    return standard_fragment("Warehouse")[PROCEDURE].decode("utf-8")


def _statements(text: str) -> list[str]:
    """The procedure's statements, without its comments."""

    body = text[text.index("create or alter procedure") :]
    body = re.sub(r"--[^\n]*", "", body)
    return [each for each in body.split(";") if each.strip()]


@weaver_test()
def test_a_warehouse_carries_the_procedure_and_the_dictionary_view(tmp_path):
    repository, item = _warehouse(tmp_path, warehouse_table("DWG.Customer"))

    owned = {
        each.identity.object_id.object: each
        for each in item.programmables
        if each.role == "programmable"
    }
    assert "Reconcile keys" in owned
    # Weaver's own content, so no item signature moves when it changes.
    assert owned["Reconcile keys"].relative_path is None
    assert owned["Reconcile keys"].origin is None
    assert f"{WAREHOUSE_ITEM}/_.{KEY_DICTIONARY.name}" in {
        str(pair.destination) for pair in repository.logical_shortcuts
    }


@weaver_test()
def test_a_lakehouse_carries_neither(tmp_path):
    repository = single_document_repository(
        tmp_path / "repo",
        item=LAKEHOUSE_ITEM,
        documents={"Tables/DWG__Customer.py": lakehouse_table("DWG.Customer")},
    )

    assert not repository[LAKEHOUSE_ITEM].programmables
    assert f"{LAKEHOUSE_ITEM}/_.{KEY_DICTIONARY.name}" not in {
        str(pair.destination) for pair in repository.logical_shortcuts
    }


@weaver_test()
def test_prune_never_removes_the_procedure():
    assert "_.reconcile keys" in _FIXED_PROCEDURES


@pytest.mark.parametrize(
    "document",
    [
        warehouse_table("DWG.Customer"),
        warehouse_table("DWG.Customer", primary_key=""),
    ],
    ids=["keyed", "unkeyed"],
)
@weaver_test()
def test_every_load_procedure_calls_it_before_anything_else(tmp_path, document):
    """A Table with no declared key calls it too: the dictionary decides."""

    _repository, item = _warehouse(tmp_path, document)
    text = _load_text(item)

    assert text.count("exec [_].[Reconcile keys]") == 1
    body = text[text.index("as\nbegin\n") :]
    first = body.index("set nocount on;") + len("set nocount on;")
    following = re.sub(r"\s*--[^\n]*", "", body[first:]).lstrip()
    assert following.startswith(CALL)
    # The repair is DDL, so it precedes every transaction the load opens.
    opened = body.find("begin transaction")
    assert opened == -1 or body.index(CALL) < opened


@weaver_test()
def test_the_call_names_an_object_whose_name_holds_a_quote(tmp_path):
    _repository, item = _warehouse(
        tmp_path, warehouse_table("DWG.Customer's"), name="DWG.Customer's"
    )

    # Doubled once as a literal, and again inside the installer's string.
    assert "@object_name = N''DWG.Customer''''s''" in _load_text(item)


@weaver_test()
def test_the_procedure_reads_the_dictionary_by_its_public_names():
    """A renamed dictionary column or key type is noticed here, not in a load."""

    text = _procedure_text()
    reads = next(each for each in _statements(text) if "[_].[KeyDictionary]" in each)

    known = {column.public_name for column in KEY_DICTIONARY.columns}
    assert set(re.findall(r"\[([^\]]+)\]", reads)) - {"_", KEY_DICTIONARY.name} <= known
    assert f"[Key type] = N'{KEY_TYPE_VOCABULARY[KEY_PRIMARY]}'" in reads

    recovers = next(each for each in _statements(text) if "[_].[Installation]" in each)
    installation = {column.public_name for column in INSTALLATION.columns}
    assert (
        set(re.findall(r"\[([^\]]+)\]", recovers)) - {"_", INSTALLATION.name}
        <= installation
    )


@weaver_test()
def test_no_statement_joins_a_system_view_to_a_user_table():
    """Fabric refuses one, so each side is read into variables of its own."""

    for statement in _statements(_procedure_text()):
        assert not ("sys.key_constraints" in statement and "[_]." in statement)


@weaver_test()
def test_the_system_views_are_read_outside_the_procedures_own_statements():
    """Read beside the dictionary in one plan, they cost every call 30 ms."""

    own = re.sub(r"N?'(?:[^']|'')*'", "''", "\n".join(_statements(_procedure_text())))

    assert "[_].[KeyDictionary]" in own
    assert "sys." not in own.replace("sys.sp_executesql", "")
    assert "from sys.key_constraints" in _procedure_text()


@weaver_test()
def test_the_procedure_names_the_constraint_as_build_does():
    assert _pk_constraint_name("[DWG].[Customer]") == "[PK_Customer]"
    assert "N' add constraint [' + replace(N'PK_' + @weaver_object" in (
        _procedure_text()
    )


@weaver_test()
def test_a_mirrored_warehouse_reads_the_destination_catalogues_dictionary():
    assert (
        "create or alter view [_].[KeyDictionary] as select * from "
        "[Mirror_Control].[_].[KeyDictionary];"
    ) in surface_view_statements("Mirror_Control")
