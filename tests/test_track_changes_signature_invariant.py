"""``Track changes`` is part of a Table's definition.

A document that differs only in the header is a changed document: its source
signature, its physical signature and its load artefact all move, so the Table
rebuilds by the ordinary rule. ``Cluster by`` beside it moves none of them.
"""

from __future__ import annotations

import pytest
from support.weaver_test import weaver_test
from test_cluster_by_signature_invariant import (
    DOCUMENTS,
    _read,
    _repository,
    _signatures,
)

TRACKED = "Track changes: true\n"

#: The documents with a primary key, which a tracked Table must have.
KEYED = [case for case in DOCUMENTS if case != "spark sql, inferred"]


@weaver_test()
@pytest.mark.parametrize("case", KEYED)
def test_the_header_changes_the_documents_signature(case):
    plain, tracked = _read(case), _read(case, TRACKED)
    assert tracked.document.tracked and not plain.document.tracked
    assert tracked.source_hash != plain.source_hash
    assert tracked.physical_signature != plain.physical_signature


@weaver_test()
@pytest.mark.parametrize("case", KEYED)
def test_the_header_written_as_its_default_is_still_a_changed_document(case):
    plain, stated = _read(case), _read(case, "Track changes: false\n")
    assert not stated.document.tracked
    assert stated.source_hash != plain.source_hash


@weaver_test()
@pytest.mark.parametrize("case", KEYED)
def test_every_signature_an_item_carries_moves_with_the_header(case, tmp_path):
    plain, item = _repository(tmp_path / "plain", case)
    tracked, _item = _repository(tmp_path / "tracked", case, TRACKED)
    before, after = _signatures(plain, item), _signatures(tracked, item)

    assert after["item"] != before["item"]
    assert after["artefacts"].keys() == before["artefacts"].keys()
    # The Table's own load procedure or module moves, and nothing shared does.
    moved = {
        identity
        for identity, signature in before["artefacts"].items()
        if after["artefacts"][identity] != signature
    }
    assert len(moved) == 1 and "Order" in next(iter(moved)), moved
    assert after["catalogue"] != before["catalogue"]


@weaver_test()
@pytest.mark.parametrize("case", KEYED)
def test_cluster_by_beside_the_header_moves_nothing(case, tmp_path):
    tracked, item = _repository(tmp_path / "tracked", case, TRACKED)
    clustered, _item = _repository(
        tmp_path / "clustered", case, TRACKED + "Cluster by: OrderDate\n"
    )
    assert _signatures(clustered, item) == _signatures(tracked, item)
