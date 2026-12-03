"""A Build that reads a source no build has made is refused before it waits.

A Warehouse view over a Lakehouse table waits for the SQL endpoint to list the
table. A table that was never built is never listed, so the Build refuses at
planning instead of timing out.
"""

from __future__ import annotations

import pytest
from factories import built_catalogue, item_bindings, shortcut_repository
from support.weaver_test import weaver_test

from weaver.build_bundle.workflow import _refuse_unbuilt_sources
from weaver.catalogue.state import Catalogue
from weaver.errors import BuildError

PRODUCER = "Lakehouse/Raw"
CONSUMER = "Warehouse/Reporting"


@pytest.fixture
def repository(tmp_path):
    return shortcut_repository(tmp_path, producer=PRODUCER, consumer=CONSUMER)


@weaver_test()
def test_a_reader_built_alone_over_an_unbuilt_table_is_refused(repository):
    with pytest.raises(BuildError) as raised:
        _refuse_unbuilt_sources(
            repository, item_bindings((CONSUMER, "Reporting_WH")), Catalogue({})
        )

    assert str(raised.value) == (
        f"{CONSUMER} reads {PRODUCER}/Tables/DWG.Customer, which has not been "
        f"built. Build them together: --item {CONSUMER} --item {PRODUCER}"
    )


@weaver_test()
def test_a_reader_built_with_its_producer_proceeds(repository):
    both = item_bindings((PRODUCER, "Raw_LH"), (CONSUMER, "Reporting_WH"))

    _refuse_unbuilt_sources(repository, both, Catalogue({}))


@weaver_test()
def test_a_reader_over_an_installed_table_proceeds(repository):
    both = item_bindings((PRODUCER, "Raw_LH"), (CONSUMER, "Reporting_WH"))

    _refuse_unbuilt_sources(
        repository,
        item_bindings((CONSUMER, "Reporting_WH")),
        built_catalogue(repository, both),
    )
