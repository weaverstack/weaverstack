"""``Cluster by`` is outside every signature a Table's document carries.

A document is read here in each language, with its header written every way
an author writes one, and signed as the same document with no header. The
document with no header signs by every byte, as it always has.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from support.weaver_test import weaver_test

from weaver.catalogue.projection import project_item_catalogue
from weaver.catalogue.tables import KEY_CLUSTER, KEY_DICTIONARY
from weaver.declaration import parse_item_repository
from weaver.declaration.model import LAKEHOUSE, WAREHOUSE, WeaverItemId
from weaver.declaration.source import content_hash, read_source_document
from weaver.errors import MetadataError
from weaver.etl import runtime_artefacts
from weaver.store import Location

HEADER = "Cluster by: OrderDate, Region\n"

PYTHON_TABLE = '''\
"""
Table ID: Sales.Order
Description: Orders.
Lineage: A source system.
Primary key: OrderId
{header}Schema:
  OrderId: bigint
  OrderDate: date
  Region: string
"""
from weaver import Table


class Sales__Order(Table):
    def read(self):
        return [], []
'''

SPARK_TABLE = """\
/*
Table ID: Sales.Order
Description: Orders.
Lineage: Inline.
Dependencies: []
Primary key: OrderId
{header}Schema:
  OrderId: bigint
  OrderDate: date
  Region: string
*/
SELECT CAST(1 AS BIGINT) AS OrderId, CAST(NULL AS DATE) AS OrderDate,
       CAST(NULL AS STRING) AS Region;
"""

SPARK_INFERRED = """\
/*
Table ID: Sales.Order
Description: Orders.
Lineage: Inline.
Dependencies: []
{header}*/
SELECT CAST(1 AS BIGINT) AS OrderId, CAST(NULL AS DATE) AS OrderDate,
       CAST(NULL AS STRING) AS Region;
"""

TSQL_TABLE = """\
/*
Table ID: Sales.Order
Description: Orders.
Lineage: Inline.
Dependencies: []
Primary key: OrderId
Identity: OrderKey
{header}Schema:
  OrderId: int
  OrderDate: date
  Region: varchar(20)
*/
select cast(1 as int) as OrderId, cast(null as date) as OrderDate,
       cast(null as varchar(20)) as Region
"""

TSQL_INFERRED = """\
/*
Table ID: Sales.Order

Description: Orders.

Lineage: Inline.

Dependencies: []

Primary key: OrderId

{header}*/
select cast(1 as int) as OrderId, cast(null as date) as OrderDate,
       cast(null as varchar(20)) as Region
"""

DOCUMENTS = {
    "python": (LAKEHOUSE, "Sales.Order.py", "Sales__Order.py", PYTHON_TABLE),
    "spark sql": (LAKEHOUSE, "Sales.Order.sql", "Sales.Order.sql", SPARK_TABLE),
    "spark sql, inferred": (
        LAKEHOUSE,
        "Sales.Order.sql",
        "Sales.Order.sql",
        SPARK_INFERRED,
    ),
    "t-sql": (WAREHOUSE, "Sales.Order.sql", "Sales.Order.sql", TSQL_TABLE),
    "t-sql, inferred": (WAREHOUSE, "Sales.Order.sql", "Sales.Order.sql", TSQL_INFERRED),
}

#: The header as an author writes it; each is the same Table, clustered.
WRITTEN = {
    "one line": HEADER,
    "other columns": "Cluster by: Region\n",
    "spaced": "Cluster by :   OrderDate,Region\n",
    "quoted": 'Cluster by: "OrderDate, Region"\n',
    "folded": "Cluster by: >-\n    OrderDate,\n    Region\n",
    "audit column": "Cluster by: OrderDate, Row insert datetime\n",
}


def _read(case, header=""):
    item_type, _name, filename, template = DOCUMENTS[case]
    return read_source_document(
        filename, template.format(header=header).encode(), item_type
    )


@weaver_test()
@pytest.mark.parametrize("case", DOCUMENTS)
def test_a_document_with_no_header_signs_by_every_byte(case):
    item_type, _name, filename, template = DOCUMENTS[case]
    data = template.format(header="").encode()
    source = read_source_document(filename, data, item_type)
    assert source.source_hash == content_hash(data)
    # Whitespace is content: only the header is ever left out.
    spaced = read_source_document(filename, data + b"\n", item_type)
    assert spaced.source_hash == content_hash(data + b"\n") != source.source_hash


@weaver_test()
@pytest.mark.parametrize("written", WRITTEN)
@pytest.mark.parametrize("case", DOCUMENTS)
def test_a_document_signs_as_it_does_without_its_header(case, written):
    plain = _read(case)
    clustered = _read(case, WRITTEN[written])
    assert clustered.document.cluster_by
    assert clustered.source_hash == plain.source_hash
    assert clustered.physical_signature == plain.physical_signature


@weaver_test()
@pytest.mark.parametrize("written", ["Cluster by:\n", "Cluster by:   \n"])
@pytest.mark.parametrize("case", DOCUMENTS)
def test_an_empty_header_is_left_out_of_the_signature_too(case, written):
    plain = _read(case)
    emptied = _read(case, written)
    assert emptied.document.declares_cluster_by
    assert emptied.document.cluster_by == ()
    assert emptied.source_hash == plain.source_hash
    assert emptied.physical_signature == plain.physical_signature


@weaver_test()
@pytest.mark.parametrize("case", DOCUMENTS)
def test_the_header_may_stand_anywhere_in_the_block(case):
    item_type, _name, filename, template = DOCUMENTS[case]
    plain = template.format(header="")
    first = plain.replace("Table ID:", HEADER + "Table ID:", 1)
    assert first != plain
    assert (
        read_source_document(filename, first.encode(), item_type).source_hash
        == _read(case).source_hash
    )


@weaver_test()
@pytest.mark.parametrize("case", DOCUMENTS)
def test_line_endings_do_not_change_what_is_signed(case):
    item_type, _name, filename, template = DOCUMENTS[case]
    windows = template.format(header=HEADER).replace("\n", "\r\n").encode()
    assert (
        read_source_document(filename, windows, item_type).source_hash
        == _read(case).source_hash
    )


@weaver_test()
def test_a_header_between_blank_lines_leaves_one_of_them():
    plain = _read("t-sql, inferred")
    clustered = _read("t-sql, inferred", HEADER + "\n")
    assert clustered.source_hash == plain.source_hash


@weaver_test()
def test_a_changed_column_set_beside_the_header_is_still_a_changed_document():
    plain = _read("t-sql")
    changed = read_source_document(
        "Sales.Order.sql",
        TSQL_TABLE.format(header=HEADER)
        .replace("Primary key: OrderId", "Primary key: OrderId, OrderDate")
        .encode(),
        WAREHOUSE,
    )
    assert changed.source_hash != plain.source_hash


@weaver_test()
def test_a_header_sharing_its_line_is_refused():
    text = PYTHON_TABLE.format(header="").replace(
        '"""\nTable ID', '"""Cluster by: OrderDate\nTable ID'
    )
    with pytest.raises(MetadataError, match="on a line of its own"):
        read_source_document("Sales__Order.py", text.encode(), LAKEHOUSE)


def _repository(root: Path, case, header=""):
    item_type, _name, filename, template = DOCUMENTS[case]
    folder = root / item_type / "Reporting"
    (folder / "schemas").mkdir(parents=True)
    (folder / "schemas" / "Sales.yml").write_text(
        "Schema ID: Sales\nDescription: Sales objects.\n", encoding="utf-8"
    )
    documents = folder / "Tables" if item_type == LAKEHOUSE else folder
    documents.mkdir(exist_ok=True)
    (documents / filename).write_text(template.format(header=header), encoding="utf-8")
    return parse_item_repository(Location(str(root))), WeaverItemId(
        item_type, "Reporting"
    )


def _signatures(repository, item):
    model = next(model for model in repository.items if model.identity == item)
    projection = project_item_catalogue(
        repository, item=item, retained=model.declarations
    )
    return {
        "item": model.signature,
        "artefacts": {
            str(artefact.identity): artefact.signature
            for artefact in runtime_artefacts(repository)
            if artefact.identity.item == item
        },
        # The clustering is one KeyDictionary row of its own, and every other
        # row is as it is without the header.
        "catalogue": {
            table: sorted(
                str(sorted(row.items(), key=str))
                for row in rows
                if row.get("key_type") != KEY_CLUSTER
            )
            for table, rows in projection.rows.items()
        },
        "clustering": sorted(
            row["signature"]
            for row in projection.rows[KEY_DICTIONARY.name]
            if row.get("key_type") == KEY_CLUSTER
        ),
    }


@weaver_test()
@pytest.mark.parametrize("case", DOCUMENTS)
def test_every_signature_an_item_carries_ignores_the_header(case, tmp_path):
    plain, item = _repository(tmp_path / "plain", case)
    clustered, _item = _repository(tmp_path / "clustered", case, HEADER)
    signed = _signatures(plain, item)
    assert signed["artefacts"]
    assert signed.pop("clustering") == []
    with_header = _signatures(clustered, item)
    # The row is signed as the Table's other rows are, header left out.
    (row_signature,) = with_header.pop("clustering")
    assert with_header == signed
    assert any(row_signature in row for row in signed["catalogue"]["TableDictionary"])


@weaver_test()
def test_a_python_table_deploys_its_module_under_its_document_signature(tmp_path):
    repository, item = _repository(tmp_path, "python", HEADER)
    (module,) = [
        artefact
        for artefact in runtime_artefacts(repository)
        if artefact.identity.item == item and artefact.is_file
    ]
    source = repository.source_documents[module.origin]
    assert module.source_signature == source.source_hash
    # The deployed bytes are the authored file, header included, with the
    # line endings it was written with.
    assert HEADER.rstrip("\n").encode() in module.installed_bytes
