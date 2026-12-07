"""The ``Track changes`` header: what it accepts, what it refuses, who reads it."""

from __future__ import annotations

import pytest
from support.weaver_test import weaver_test

from weaver.declaration.metadata import (
    PYTHON,
    SPARK_SQL,
    SQL,
    TRACK_CHANGES,
    parse_document,
)
from weaver.errors import MetadataError
from weaver.runtime.load_contract import LoadContract

HEADER = (
    "Table ID: Sales.Order\nDescription: Orders.\nLineage: A file.\n"
    "Dependencies: []\nPrimary key: OrderId\n"
    "Schema:\n  OrderId: bigint\n  Region: string\n"
)
LANGUAGES = [SQL, SPARK_SQL, PYTHON]


def _document(extra="", *, language=SQL, header=HEADER):
    return parse_document(header + extra, language=language)


@weaver_test()
@pytest.mark.parametrize("language", LANGUAGES)
def test_a_table_is_untracked_unless_it_says_otherwise(language):
    for extra in ("", "Track changes: false\n", "Track changes:\n"):
        document = _document(extra, language=language)
        assert document.tracked is False
        assert LoadContract.from_document(document).tracked is False


@weaver_test()
@pytest.mark.parametrize("language", LANGUAGES)
def test_a_table_on_either_engine_tracks_changes(language):
    document = _document("Track changes: true\n", language=language)
    assert document.tracked is True
    assert LoadContract.from_document(document).tracked is True


@weaver_test()
@pytest.mark.parametrize("value", ["yes please", "1", "[true]", '"true"', "versions"])
def test_the_header_is_a_flag(value):
    with pytest.raises(MetadataError, match="Track changes must be a boolean"):
        _document(f"Track changes: {value}\n")


@weaver_test()
@pytest.mark.parametrize("language", LANGUAGES)
def test_tracking_needs_a_primary_key(language):
    header = HEADER.replace("Primary key: OrderId\n", "")
    with pytest.raises(MetadataError) as refused:
        _document("Track changes: true\n", language=language, header=header)
    assert str(refused.value) == (
        "Track changes: true requires a Primary key, which says which row a load "
        "replaces. Declare Primary key or remove Track changes"
    )
    # Switched off, the header asks for nothing.
    assert not _document(
        "Track changes: false\n", language=language, header=header
    ).tracked


@weaver_test()
@pytest.mark.parametrize("language", [SQL, SPARK_SQL])
def test_a_table_weaver_does_not_load_cannot_track_changes(language):
    with pytest.raises(MetadataError) as refused:
        _document("Has load procedure: false\nTrack changes: true\n", language=language)
    assert str(refused.value) == (
        "Track changes: true is not supported with Has load procedure: false, "
        "because Weaver's load is what keeps the rows it replaces. Remove Track "
        "changes, or let Weaver load the table"
    )


@weaver_test()
@pytest.mark.parametrize(
    "kind, language",
    [("View", SQL), ("View", SPARK_SQL), ("Folder", PYTHON)],
)
def test_only_a_table_tracks_changes(kind, language):
    header = (
        f"{kind} ID: Sales.Order\nDescription: Orders.\nLineage: A file.\n"
        "Dependencies: []\nTrack changes: true\n"
    )
    with pytest.raises(MetadataError, match="Track changes belongs to Table"):
        parse_document(header, language=language)


@weaver_test()
@pytest.mark.parametrize("kind", ["Test", "Assumption"])
def test_a_validation_tracks_nothing(kind):
    header = f"{kind} ID: Sales.Order\nDescription: Orders.\nTrack changes: true\n"
    with pytest.raises(MetadataError, match="Track changes belongs to Table"):
        parse_document(header, language=SQL)


@weaver_test()
@pytest.mark.parametrize("stated", ["", "Prohibit rebuild: true\n"])
def test_tracking_is_independent_of_prohibit_rebuild(stated):
    document = _document(stated + "Track changes: true\n")
    assert document.tracked and document.prohibit_rebuild is bool(stated)


@weaver_test()
def test_the_header_adds_no_column():
    tracked = _document("Track changes: true\n")
    assert tracked.effective_schema == _document().effective_schema


@weaver_test()
def test_the_header_has_one_spelling():
    assert TRACK_CHANGES == "Track changes"
    with pytest.raises(MetadataError, match="unknown metadata key"):
        _document("Track Changes: true\n")
