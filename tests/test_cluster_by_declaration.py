"""The ``Cluster by`` header: what it accepts and what it refuses."""

from __future__ import annotations

import pytest
from support.weaver_test import weaver_test

from weaver.declaration.clustering import clusterable
from weaver.declaration.columns import metadata_column_references
from weaver.declaration.metadata import PYTHON, SPARK_SQL, SQL, parse_document
from weaver.errors import MetadataError

HEADER = (
    "Table ID: Sales.Order\nDescription: Orders.\nLineage: A file.\n"
    "Dependencies: []\nPrimary key: OrderId\n"
)
SCHEMA = (
    "Schema:\n  OrderId: {key}\n  OrderDate: date\n  Region: {text}\n  Flag: {flag}\n"
)
WAREHOUSE_SCHEMA = SCHEMA.format(key="int", text="varchar(20)", flag="bit")
LAKEHOUSE_SCHEMA = SCHEMA.format(key="bigint", text="string", flag="boolean")


def _document(extra="", *, language=SQL, schema=None):
    if schema is None:
        schema = WAREHOUSE_SCHEMA if language == SQL else LAKEHOUSE_SCHEMA
    return parse_document(HEADER + schema + extra, language=language)


@weaver_test()
@pytest.mark.parametrize("language", [SQL, SPARK_SQL, PYTHON])
def test_a_table_names_the_columns_it_is_clustered_by(language):
    document = _document("Cluster by: OrderDate, Region\n", language=language)
    assert document.declared_cluster_by == ("OrderDate", "Region")
    assert document.cluster_by == ("OrderDate", "Region")


@weaver_test()
@pytest.mark.parametrize("language", [SQL, SPARK_SQL, PYTHON])
def test_a_table_with_no_header_is_not_clustered(language):
    document = _document(language=language)
    assert not document.declares_cluster_by
    assert document.declared_cluster_by == () and document.cluster_by == ()


@weaver_test()
@pytest.mark.parametrize("language", [SQL, SPARK_SQL, PYTHON])
@pytest.mark.parametrize(
    "written", ["Cluster by:\n", "Cluster by: \n", 'Cluster by: ""\n']
)
def test_an_empty_header_says_the_table_is_not_clustered(language, written):
    document = _document(written, language=language)
    assert document.declares_cluster_by
    assert document.declared_cluster_by == () and document.cluster_by == ()


@weaver_test()
@pytest.mark.parametrize(
    "language, delete_datetime",
    [
        (SQL, "Row delete datetime"),
        (SPARK_SQL, "row_delete_datetime"),
        (PYTHON, "row_delete_datetime"),
    ],
)
def test_a_tracked_table_is_clustered_by_its_delete_datetime_unless_it_says_otherwise(
    language, delete_datetime
):
    tracked = "Track changes: true\n"
    default = _document(tracked, language=language)
    assert not default.declares_cluster_by
    assert default.cluster_by == (delete_datetime,)
    # The default is a Weaver column, so no built column is looked for.
    assert not [
        reference
        for reference in metadata_column_references(default)
        if reference[0] == "Cluster by"
    ]

    stated = _document(tracked + "Cluster by: OrderDate\n", language=language)
    assert stated.cluster_by == ("OrderDate",)
    both = _document(
        tracked + "Cluster by: OrderId, Row delete datetime\n", language=language
    )
    assert both.cluster_by == ("OrderId", delete_datetime)
    empty = _document(tracked + "Cluster by:\n", language=language)
    assert empty.declares_cluster_by and empty.cluster_by == ()
    # Switched off, the header brings no default.
    assert _document("Track changes: false\n", language=language).cluster_by == ()


@weaver_test()
@pytest.mark.parametrize(
    "language, written, physical",
    [
        (SQL, "Row delete datetime", "Row delete datetime"),
        (SQL, "row_delete_datetime", "Row delete datetime"),
        (SPARK_SQL, "Row delete datetime", "row_delete_datetime"),
        (SPARK_SQL, "row_delete_datetime", "row_delete_datetime"),
        (SPARK_SQL, "Row signature", "row_signature"),
    ],
)
def test_an_audit_column_is_named_in_either_spelling(language, written, physical):
    document = _document(f"Cluster by: OrderDate, {written}\n", language=language)
    assert document.cluster_by == ("OrderDate", physical)
    # A Weaver column is not among the built columns a reference resolves to.
    assert ("Cluster by", "OrderDate") in metadata_column_references(document)
    assert ("Cluster by", physical) not in metadata_column_references(document)


@weaver_test()
@pytest.mark.parametrize(
    "header, declares, columns",
    [
        ("", False, ()),
        ("Cluster by:\n", True, ()),
        ("Cluster by: OrderDate\n", True, ("OrderDate",)),
    ],
    ids=["no header", "an empty header", "a column"],
)
def test_an_empty_header_is_a_statement_and_no_header_is_silence(
    header, declares, columns
):
    """Silence says nothing about an installed table; an empty header says
    it is not clustered."""

    document = _document(header)
    assert document.declares_cluster_by is declares
    assert document.cluster_by == columns


@weaver_test()
def test_the_identity_column_may_be_named():
    document = _document("Identity: OrderKey\nCluster by: OrderKey\n")
    assert document.cluster_by == ("OrderKey",)


@weaver_test()
@pytest.mark.parametrize(
    "value, message",
    [
        ("[OrderDate, Region]", "must be comma-separated text, not a YAML list"),
        ("[]", "must be comma-separated text, not a YAML list"),
        ("OrderDate, OrderDate", "must not repeat columns"),
        ("OrderDate,", "must not contain empty column names"),
        ("true", "must be comma-separated text"),
        ("OrderId, OrderDate, Region, A, B", "names 5 columns"),
        ("Missing", "not in Schema: Missing"),
    ],
)
def test_a_malformed_header_is_refused_when_the_document_is_parsed(value, message):
    schema = WAREHOUSE_SCHEMA + "  A: int\n  B: int\n"
    with pytest.raises(MetadataError, match=message):
        _document(f"Cluster by: {value}\n", schema=schema)


@weaver_test()
@pytest.mark.parametrize(
    "language, value",
    [
        (SQL, "Row delete datetime, row_delete_datetime"),
        (SPARK_SQL, "Row delete datetime, row_delete_datetime"),
        (SPARK_SQL, "row_delete_datetime, Row_Delete_Datetime"),
        (SPARK_SQL, "Row signature, row_signature"),
    ],
)
def test_a_weaver_column_named_in_both_spellings_is_a_repeat(language, value):
    with pytest.raises(MetadataError, match="Cluster by must not repeat columns"):
        _document(f"Cluster by: {value}\n", language=language)


@weaver_test()
def test_four_columns_are_accepted():
    schema = WAREHOUSE_SCHEMA + "  A: int\n"
    document = _document("Cluster by: OrderId, OrderDate, Region, A\n", schema=schema)
    assert len(document.cluster_by) == 4


@weaver_test()
@pytest.mark.parametrize(
    "language, type_",
    [
        (SQL, "bit"),
        (SQL, "uniqueidentifier"),
        (SQL, "varbinary(32)"),
        (SQL, "varchar(max)"),
        (SPARK_SQL, "boolean"),
        (SPARK_SQL, "BINARY"),
        (SPARK_SQL, "variant"),
        (SPARK_SQL, "array<int>"),
        (SPARK_SQL, "map<string, int>"),
        (SPARK_SQL, "struct<code:string>"),
    ],
)
def test_a_type_the_engine_cannot_cluster_is_refused(language, type_):
    engine = "Warehouse" if language == SQL else "Lakehouse"
    schema = f"Schema:\n  OrderId: int\n  Odd: {type_}\n"
    with pytest.raises(MetadataError) as refused:
        _document("Cluster by: Odd\n", language=language, schema=schema)
    assert str(refused.value) == (
        f"Cluster by names Odd, and a {engine} cannot cluster by its type, {type_}. "
        "Name a column of another type, or remove Odd from Cluster by"
    )


@weaver_test()
def test_a_warehouse_cannot_cluster_by_its_row_signature():
    with pytest.raises(MetadataError, match=r"cannot cluster by its type, varbinary"):
        _document("Cluster by: Row signature\n")


@weaver_test()
def test_a_table_with_no_key_has_no_row_signature_to_cluster_by():
    header = HEADER.replace("Primary key: OrderId\n", "")
    with pytest.raises(MetadataError, match="only a table with a Primary key"):
        parse_document(
            header + LAKEHOUSE_SCHEMA + "Cluster by: row_signature\n",
            language=SPARK_SQL,
        )


@weaver_test()
@pytest.mark.parametrize(
    "type_, warehouse, expected",
    [
        ("decimal(18, 2)", True, True),
        ("datetime2(6)", True, True),
        ("varchar(8000)", True, True),
        ("VARBINARY(max)", True, False),
        ("array<int>", False, False),
        ("struct<a:boolean>", False, False),
        ("Map<string, int>", False, False),
        ("timestamp_ntz", False, True),
        ("Boolean", False, False),
    ],
)
def test_what_each_engine_clusters(type_, warehouse, expected):
    assert clusterable(type_, warehouse=warehouse) is expected


@weaver_test()
@pytest.mark.parametrize(
    "kind, language",
    [("View", SQL), ("View", SPARK_SQL), ("Folder", PYTHON)],
)
def test_only_a_table_is_clustered(kind, language):
    header = (
        f"{kind} ID: Sales.Order\nDescription: Orders.\nLineage: A file.\n"
        "Dependencies: []\nCluster by: OrderDate\n"
    )
    with pytest.raises(MetadataError, match="Cluster by belongs to Table"):
        parse_document(header, language=language)


@weaver_test()
@pytest.mark.parametrize("kind", ["Test", "Assumption"])
def test_a_validation_is_not_clustered(kind):
    header = f"{kind} ID: Sales.Order\nDescription: Orders.\nCluster by: OrderDate\n"
    with pytest.raises(MetadataError, match="Cluster by belongs to Table"):
        parse_document(header, language=SQL)


@weaver_test()
def test_an_inferred_table_defers_its_columns_to_the_build():
    document = parse_document(
        HEADER + "Cluster by: OrderDate, Anything\n", language=SQL
    )
    assert document.cluster_by == ("OrderDate", "Anything")
    references = metadata_column_references(document)
    assert ("Cluster by", "OrderDate") in references
    assert ("Cluster by", "Anything") in references
