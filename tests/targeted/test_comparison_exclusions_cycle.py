"""``Comparison exclusions``: columns a keyed load writes but does not compare.

A provenance column, the file a row came from or when it was extracted, moves on
every load even when the row's content has not. Compared, it would make every
row look changed. ``Comparison columns`` can leave it out only by naming every
other column, which on a wide table is a long list to keep in step with the
schema. ``Comparison exclusions`` names the columns to leave out instead:

.. code-block:: text

    compared = every non-key, non-audit column − Comparison exclusions

An excluded column is still written whenever its row is written, so a row with
a compared change takes the new provenance with it. A row whose only change is
an excluded column is not written at all and keeps what it stored.

The rule reaches both engines through the row signature, the one digest a keyed
load compares. Proved here for the Delta load against the recording Spark
double, and for the Warehouse procedure by reading its generated text. Neither
double evaluates SQL, so "unchanged after load" is proved as its three parts:
the excluded column is outside the signature, only a row whose signature
differs is classified as a change, and a changed row's write sets every
non-key column, the excluded one included.
"""

from __future__ import annotations

import textwrap

import pytest
from support.generated_load import procedure
from support.weaver_test import weaver_test
from test_comparison_columns_representation import _project, _recorded, _table
from test_delta_load_execution_boundary import (
    BUSY,
    NO_OP,
    _contract,
    _Lakehouse,
    _Spark,
    _Staged,
)

from weaver.catalogue.tables import TABLE_DICTIONARY
from weaver.declaration import read_source_document
from weaver.declaration.columns import resolve_build_columns
from weaver.declaration.metadata import PYTHON, SPARK_SQL, SQL, parse_document
from weaver.declaration.model import WAREHOUSE, WeaverItemId
from weaver.errors import BuildError, MetadataError
from weaver.runtime.load_contract import LoadContract
from weaver.runtime.table_load import _comparison_columns, load_table

HEADER = """Table ID: Sales.Customer

Description: Customers.

Lineage: The sales system.

Primary key: Customer id

Schema:
  Customer id: string
  Customer name: string
  Email: string
  Source file: string
"""

EXCLUDED = HEADER.replace(
    "Primary key: Customer id",
    "Primary key: Customer id\n\nComparison exclusions: Source file",
)


def _parse(header: str, *, language: str = PYTHON):
    return parse_document(header, language=language)


def _add(header: str, line: str) -> str:
    return header.replace(
        "Primary key: Customer id", f"Primary key: Customer id\n\n{line}"
    )


# --- the declaration ----------------------------------------------------------


@weaver_test()
def test_excluded_columns_are_left_out_of_the_default_comparison():
    document = _parse(EXCLUDED)

    assert document.declared_comparison_exclusions == ("Source file",)
    assert document.declared_comparison_columns == ()
    assert document.comparison_columns == ("Customer name", "Email")


@weaver_test()
def test_without_exclusions_every_non_key_column_is_compared():
    assert _parse(HEADER).comparison_columns == (
        "Customer name",
        "Email",
        "Source file",
    )


@weaver_test()
def test_exclusions_are_a_comma_separated_column_set():
    document = _parse(_add(HEADER, "Comparison exclusions: Source file, Email"))

    assert document.declared_comparison_exclusions == ("Source file", "Email")
    assert document.comparison_columns == ("Customer name",)


@weaver_test()
def test_exclusions_refuse_a_yaml_list():
    with pytest.raises(MetadataError, match="column set"):
        _parse(_add(HEADER, "Comparison exclusions:\n  - Source file"))


@weaver_test()
def test_declaring_both_comparison_keys_is_refused():
    both = _add(EXCLUDED, "Comparison columns: Customer name")

    with pytest.raises(
        MetadataError,
        match="Comparison columns and Comparison exclusions are both declared",
    ):
        _parse(both)


@weaver_test()
def test_an_excluded_column_must_be_in_the_schema():
    with pytest.raises(
        MetadataError, match="Comparison exclusions names column.*not in Schema: Ghost"
    ):
        _parse(_add(HEADER, "Comparison exclusions: Ghost"))


@weaver_test()
def test_an_excluded_column_must_not_be_a_primary_key_column():
    with pytest.raises(
        MetadataError,
        match="Comparison exclusions must not include Primary key columns; "
        "remove: Customer id",
    ):
        _parse(_add(HEADER, "Comparison exclusions: Customer id"))


@pytest.mark.parametrize("key", ["Comparison exclusions", "Comparison columns"])
@weaver_test()
def test_change_detection_must_not_name_the_identity_column(key):
    """The engine assigns the identity on insert, so it is never compared."""

    with_identity = _add(HEADER, f"Identity: Customer sk\n\n{key}: Customer sk")

    with pytest.raises(
        MetadataError, match=f"{key} must not name Identity column 'Customer sk'"
    ):
        _parse(with_identity)


@weaver_test()
def test_exclusions_require_a_primary_key():
    without_key = EXCLUDED.replace("Primary key: Customer id\n\n", "")

    with pytest.raises(MetadataError, match="Comparison exclusions require a Primary"):
        _parse(without_key)


@weaver_test()
def test_an_inferred_table_checks_its_exclusions_against_the_built_columns():
    """With no Schema the columns are known at build, so the check waits for it."""

    document = parse_document(
        textwrap.dedent(
            """
            Table ID: Sales.Customer
            Description: x
            Lineage: y
            Primary key: Customer id
            Comparison exclusions: Nope
            """
        ).lstrip(),
        language=SQL,
    )

    with pytest.raises(BuildError, match="Comparison exclusions names column 'Nope'"):
        resolve_build_columns(document, ("Customer id", "Source file"))


@weaver_test()
def test_changing_exclusions_changes_the_signature_build_compares():
    """The key is document text, as every header key is: a change is a redefinition."""

    def signature(header: str) -> str:
        source = f"/*\n{header}*/\nselect 1\n".replace("string", "varchar(50)")
        return read_source_document(
            "Sales.Customer.sql", source.encode("utf-8"), WAREHOUSE
        ).effective_signature

    assert signature(HEADER) != signature(EXCLUDED)
    assert signature(EXCLUDED) != signature(
        _add(HEADER, "Comparison exclusions: Email")
    )


# --- the load contract --------------------------------------------------------


@weaver_test()
def test_a_declared_schema_resolves_the_compared_set_into_the_contract():
    contract = LoadContract.from_document(_parse(EXCLUDED))

    assert contract.comparison_columns == ("Customer name", "Email")
    assert contract.comparison_exclusions == ("Source file",)


@weaver_test()
def test_an_inferred_table_applies_exclusions_to_the_target_columns():
    """No Schema, so the load reads the target's columns and leaves these out."""

    inferred = LoadContract.from_document(
        parse_document(
            "Table ID: Sales.Customer\n\nDescription: x\n\nLineage: y\n\n"
            "Dependencies: []\n\nPrimary key: Customer id\n\n"
            "Comparison exclusions: Source file\n",
            language=SPARK_SQL,
        )
    )
    physical = ("Customer id", "Customer name", "Email", "Source file")

    assert inferred.comparison_columns == ()
    assert _comparison_columns(inferred, physical) == ("Customer name", "Email")


@weaver_test()
def test_excluding_every_non_key_column_compares_nothing():
    """Then a matched row never updates, as on a table that is all key."""

    contract = LoadContract.from_document(
        _parse(_add(HEADER, "Comparison exclusions: Customer name, Email, Source file"))
    )
    physical = ("Customer id", "Customer name", "Email", "Source file")

    assert contract.comparison_columns == ()
    assert _comparison_columns(contract, physical) == ()


# --- the Delta load -----------------------------------------------------------

#: The recording double's target, with a provenance column beside the business
#: columns ``test_delta_load_execution_boundary`` uses.
DELTA_TARGET = (
    ("Customer id", "string"),
    ("Customer name", "string"),
    ("Email", "string"),
    ("Source file", "string"),
    ("row_insert_datetime", "timestamp"),
    ("row_update_datetime", "timestamp"),
    ("row_delete_datetime", "timestamp"),
    ("row_signature", "string"),
)


def _delta_load(counts, contract):
    spark = _Spark(counts=counts, target_columns=DELTA_TARGET)
    load_table(
        spark,
        contract=contract,
        lakehouse=_Lakehouse(),
        staging_frame=_Staged(tuple(name for name, _ in DELTA_TARGET[:4])),
    )
    return spark


def _proposed_signature(spark) -> str:
    """The signature expression the load classifies changes with."""

    (statement,) = [one for one in spark.statements if "WITH weaver_proposed" in one]
    return "sha2(" + statement.split("sha2(", 1)[1].split(" AS `row_signature`")[0]


#: The double's target is ``DWG.Customer``, so the declared contract is
#: restated under that name with what the document resolved.
DECLARED = _contract(
    comparison_columns=LoadContract.from_document(_parse(EXCLUDED)).comparison_columns,
    comparison_exclusions=("Source file",),
)
INFERRED = _contract(comparison_exclusions=("Source file",))


@pytest.mark.parametrize("contract", [DECLARED, INFERRED], ids=["declared", "inferred"])
@weaver_test()
def test_the_delta_signature_leaves_the_excluded_column_out(contract):
    signature = _proposed_signature(_delta_load(BUSY, contract))

    assert "s.`Customer name`" in signature
    assert "s.`Email`" in signature
    assert "Source file" not in signature


@weaver_test()
def test_without_exclusions_the_delta_signature_covers_the_provenance_column():
    """Guards the test above from passing because the column never reached it."""

    signature = _proposed_signature(_delta_load(BUSY, _contract()))

    assert "s.`Source file`" in signature


@pytest.mark.parametrize("contract", [DECLARED, INFERRED], ids=["declared", "inferred"])
@weaver_test()
def test_a_delta_row_whose_only_change_is_excluded_is_not_written(contract):
    """Its signature matches, so it is not classified, so the merge never sees it.

    The classification keeps only a row whose proposed signature differs from the
    stored one, and with nothing else classified there is no merge at all: the
    stored row, its old provenance included, stays as it was.
    """

    spark = _delta_load(NO_OP, contract)

    (proposed,) = [one for one in spark.statements if "WITH weaver_proposed" in one]
    assert "q.`row_signature` <> t.`row_signature`" in proposed
    assert spark.mutations == []


@pytest.mark.parametrize("contract", [DECLARED, INFERRED], ids=["declared", "inferred"])
@weaver_test()
def test_a_delta_row_with_a_compared_change_writes_the_excluded_column_too(contract):
    spark = _delta_load(BUSY, contract)

    (written,) = spark.mutations
    update = written.split("THEN UPDATE SET")[1].split("WHEN NOT MATCHED")[0]
    assert "t.`Customer name` = chg.`Customer name`" in update
    assert "t.`Source file` = chg.`Source file`" in update
    insert = written.split("THEN INSERT")[1]
    assert "`Source file`" in insert


# --- the Warehouse load -------------------------------------------------------

WAREHOUSE_TABLE = f"/*\n{EXCLUDED}*/\nselect 1\n".replace("string", "varchar(200)")

#: The same table with its columns left for the build to infer.
WAREHOUSE_INFERRED = """/*
Table ID: Sales.Customer

Description: Customers.

Lineage: The sales system.

Primary key: Customer id

Comparison exclusions: Source file
*/
select [Customer id], [Customer name], [Email], [Source file] from [Src].[Raw]
"""


def _installer(source: str) -> str:
    document = read_source_document(
        "Sales.Customer.sql", source.encode("utf-8"), WAREHOUSE
    )
    return document.create_load(
        item=WeaverItemId("Warehouse", "Reporting")
    ).payload.decode()


def _signature_filter(installer: str) -> str:
    """The predicate choosing which of the target's columns are signed."""

    block = installer.split(";with comparison_columns as (")[1].split(")\nselect")[0]
    return block.rsplit("and ", 1)[1].strip()


@weaver_test()
def test_a_declared_warehouse_table_signs_only_the_compared_columns():
    assert _signature_filter(_installer(WAREHOUSE_TABLE)) == (
        "lower(c.name) in (N'customer name', N'email')"
    )


@weaver_test()
def test_an_inferred_warehouse_table_leaves_the_excluded_column_unsigned():
    """Settled against ``sys.columns`` at install, beside the key it also skips."""

    assert _signature_filter(_installer(WAREHOUSE_INFERRED)) == (
        "lower(c.name) not in (N'customer id', N'source file')"
    )


@weaver_test()
def test_a_warehouse_table_without_exclusions_is_generated_as_before():
    plain = WAREHOUSE_INFERRED.replace("\nComparison exclusions: Source file\n", "")

    assert _signature_filter(_installer(plain)) == (
        "lower(c.name) not in (N'customer id')"
    )


@pytest.mark.parametrize(
    "source", [WAREHOUSE_TABLE, WAREHOUSE_INFERRED], ids=["declared", "inferred"]
)
@weaver_test()
def test_a_warehouse_change_is_a_signature_difference_and_writes_every_column(
    source,
):
    """Only a differing signature updates, and the update sets every non-key column.

    The update list excludes only the key, so a row updated for a compared change
    takes the excluded column's new value; a row whose only change is excluded
    signs the same and is not updated.
    """

    installer = _installer(source)
    update = installer.split(";with update_columns as (")[1].split(")\nselect")[0]

    assert update.rstrip().endswith("and lower(c.name) not in (N'customer id')")
    assert "q.[Row signature] <> t.[Row signature]" in procedure(installer)


@weaver_test()
def test_a_warehouse_table_excluding_every_non_key_column_signs_nothing():
    """The signed set is empty, so a matched row never updates."""

    everything = WAREHOUSE_INFERRED.replace(
        "Comparison exclusions: Source file",
        "Comparison exclusions: Customer name, Email, Source file",
    )

    assert _signature_filter(_installer(everything)) == (
        "lower(c.name) not in (N'customer id', N'customer name', N'email', "
        "N'source file')"
    )


# --- the catalogue ------------------------------------------------------------


@weaver_test()
def test_the_catalogue_records_exclusions_as_they_were_written(tmp_path):
    root = _project(tmp_path / "excluded")
    document = _table(root, columns=("CustomerId", "CustomerName", "SourceFile"))
    text = document.read_text(encoding="utf-8")
    document.write_text(
        text.replace(
            "Primary key: CustomerId\n",
            "Primary key: CustomerId\n\nComparison exclusions: SourceFile\n",
        ),
        encoding="utf-8",
    )

    row, parsed = _recorded(root)

    assert row["comparison_exclusions"] == "SourceFile"
    assert row["comparison_columns"] is None
    assert LoadContract.from_document(parsed).comparison_columns == ("CustomerName",)
    assert TABLE_DICTIONARY.column("comparison_exclusions") is not None


@weaver_test()
def test_a_table_that_excluded_nothing_records_nothing(tmp_path):
    root = _project(tmp_path / "default")
    _table(root, columns=("CustomerId", "CustomerName", "SourceFile"))

    row, _parsed = _recorded(root)

    assert row["comparison_exclusions"] is None


@weaver_test()
def test_an_older_catalogue_gains_the_exclusions_column_in_place(tmp_path):
    """A catalogue built before the key existed keeps every row it holds."""

    from test_semantic_model_build_cycle import bundle_for, prepared
    from test_semantic_model_catalogue_cycle import ITEM as MODEL

    from weaver.build_bundle.workflow import BuildState
    from weaver.catalogue.connection import catalogue_connection
    from weaver.catalogue.state import (
        CHECKED_TABLES,
        Catalogue,
        read_catalogue_state,
    )

    _, repository, bindings, session, state = prepared(tmp_path)
    session.answer_tsql(
        "SELECT TABLE_NAME, COLUMN_NAME, IS_NULLABLE FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = N'_'",
        [
            {
                "TABLE_NAME": table.name,
                "COLUMN_NAME": table.public_name_of(column.name),
                "IS_NULLABLE": "NO" if column.not_null else "YES",
            }
            for table in CHECKED_TABLES
            for column in table.columns
            if (table.name, column.name) != ("TableDictionary", "comparison_exclusions")
        ],
    )

    catalogue = Catalogue.from_mapping(
        read_catalogue_state(catalogue_connection(session), (MODEL,)).to_mapping()
    )
    bundle = bundle_for(
        tmp_path,
        repository,
        bindings,
        BuildState(catalogue, state.target_inventories),
        "comparison-exclusions-upgrade",
    )
    upgrade = next(
        action
        for _, _, action in bundle.plan.actions()
        if action.id == "upgrade-catalogue"
    )
    sql = bundle.store.read(bundle.location / upgrade.payload).decode()

    assert set(catalogue.schema_additions) == {
        ("TableDictionary", "Comparison exclusions")
    }
    assert (
        "ALTER TABLE [_].[TableDictionary] ADD [Comparison exclusions] "
        "varchar(max) NULL;" in sql
    )
    assert "DROP " not in sql
    assert "DELETE FROM" not in sql
