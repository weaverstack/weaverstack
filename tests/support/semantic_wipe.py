"""Recorded catalogue answers for semantic wipe tests."""

from weaver.catalogue.connection import CatalogueConnection
from weaver.catalogue.reader import read_table
from weaver.catalogue.tables import INSTALLATION, RUNTIME_TABLES


def catalogue_answers(rows):
    # The Installation rows given, in a catalogue that holds every runtime table.
    shape = [
        {
            "TABLE_NAME": table.name,
            "COLUMN_NAME": table.public_name_of(name),
            "IS_NULLABLE": "NO",
        }
        for table in (INSTALLATION, *RUNTIME_TABLES)
        for name in table.physical_columns
    ]
    asked = []

    def discover(statement):
        asked.append(statement)
        return shape if len(asked) == 1 else []

    read_table(CatalogueConnection(discover), INSTALLATION)
    assert len(asked) == 2
    values = [
        {name: row.get(name) for name in INSTALLATION.column_names} for row in rows
    ]
    return {asked[0]: shape, asked[1]: values}
