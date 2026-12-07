"""``Track changes`` switched on an installed Table, either way.

The header is part of a Table's definition, so switching it is a changed
document. A Table that is rebuilt takes it by the ordinary rule: it is
dropped, created as its document now declares and set to load. A Table whose
data is kept, by Prohibit rebuild or ``no_rebuild``, is refused before any
work, in both directions, as a changed key is: kept under the other
declaration, its rows would not be what its load compares with.

Every case drives the public ``weaver.build`` over one settled estate
(:mod:`support.build_lifecycle`) and reads what the estate holds afterwards.
"""

from __future__ import annotations

import copy

import pytest
from support.build_lifecycle import Lifecycle, is_sentinel
from support.weaver_test import weaver_test
from test_cluster_by_property_cycle import (
    ENGINES,
    LAKE,
    TARGETS,
    WAREHOUSE,
    Table,
    created_clustered,
    held,
    work,
)

#: On each engine: a Table of each declaration, rebuilt freely or protected.
PLAIN = {LAKE: Table(LAKE, "Order"), WAREHOUSE: Table(WAREHOUSE, "Ledger")}
TRACKED = {LAKE: Table(LAKE, "History"), WAREHOUSE: Table(WAREHOUSE, "Journal")}
GUARDED = {
    LAKE: Table(LAKE, "Guard", protected=True),
    WAREHOUSE: Table(WAREHOUSE, "Vault", protected=True),
}
GUARDED_TRACKED = {
    LAKE: Table(LAKE, "Archive", protected=True),
    WAREHOUSE: Table(WAREHOUSE, "Annals", protected=True),
}
INSTALLED_TRACKED = {*TRACKED.values(), *GUARDED_TRACKED.values()}
TABLES = (*PLAIN.values(), *GUARDED.values(), *INSTALLED_TRACKED)
DELETE_DATETIME = {LAKE: "row_delete_datetime", WAREHOUSE: "Row delete datetime"}

#: Each direction: the Table it starts from, and what its document then says.
SWITCHES = {
    "on": (PLAIN, GUARDED, True),
    "off": (TRACKED, GUARDED_TRACKED, False),
}


def project() -> dict[str, str]:
    files = {
        f"{item}/schemas/Sales.yml": "Schema ID: Sales\nDescription: Sales.\n"
        for item in TARGETS
    }
    for table in TABLES:
        files[table.path] = table.write(tracked=table in INSTALLED_TRACKED)
    return files


@pytest.fixture(scope="module")
def settled(tmp_path_factory):
    """The estate built, loaded and settled: an unchanged Build plans nothing."""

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


def recorded(life, table) -> bool | None:
    """What ``_.TableDictionary`` records of whether the Table tracks changes."""

    return next(
        row.get("track_changes")
        for row in life.table_rows("TableDictionary")
        if (row["item_type"], row["item_name"]) == tuple(table.item.split("/"))
        and row["object_name"] == table.name
    )


def everything(life):
    return copy.deepcopy((life.rows, life.physical, life.contents))


# --- the estate as it starts --------------------------------------------------------


@weaver_test()
def test_the_catalogue_records_which_tables_track_changes(life):
    for table in TABLES:
        assert recorded(life, table) == (True if table in INSTALLED_TRACKED else None)


# --- a Table whose data is kept ------------------------------------------------------


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("switch", SWITCHES)
def test_a_table_kept_by_prohibit_rebuild_refuses_the_header_switched(
    life, engine, switch
):
    _plain, guarded, tracked = SWITCHES[switch]
    table = guarded[engine]
    before = everything(life)
    life.edit(table.path, table.write(tracked=tracked))

    step = life.build()

    assert str(step.error) == (
        "These objects cannot keep their data, because the new document changes "
        "their kind or physical shape and their data would be kept under a "
        f"definition it does not match:\n  {table.identity}, kept by Prohibit "
        f"rebuild: Track changes {str(not tracked).lower()} becomes "
        f"{str(tracked).lower()}\nTo change its kind or shape, name it in "
        "rebuild, and not in no_rebuild, to reset its data; or keep its "
        "declared kind and shape."
    )
    # Before any work: nothing in the estate or the catalogue moved.
    assert everything(life) == before
    # A dry run refuses the same way.
    assert "Track changes" in str(life.build(dry_run=True).error)


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("switch", SWITCHES)
def test_a_table_named_in_no_rebuild_refuses_the_header_switched(life, engine, switch):
    plain, _guarded, tracked = SWITCHES[switch]
    table = plain[engine]
    before = everything(life)
    life.edit(table.path, table.write(tracked=tracked))

    step = life.build(no_rebuild=[table.qualified])

    assert (
        f"  {table.identity}, named in --no-rebuild: Track changes "
        f"{str(not tracked).lower()} becomes {str(tracked).lower()}\n"
    ) in str(step.error)
    assert everything(life) == before


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("switch", SWITCHES)
def test_the_remedy_is_to_name_the_table_in_rebuild(life, engine, switch):
    _plain, guarded, tracked = SWITCHES[switch]
    table = guarded[engine]
    life.edit(table.path, table.write(tracked=tracked))

    step = life.build(rebuild=[table.qualified], confirm=lambda *_: True)

    assert step.error is None and step.result.succeeded, step.statuses
    assert life.content(table.target, "tables", table.qualified) == "empty"
    assert recorded(life, table) == (True if tracked else None)
    assert not work(life.build())


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("kept", ["Prohibit rebuild", "no_rebuild"])
def test_a_kept_tracked_table_is_altered_for_any_other_change(life, engine, kept):
    """The header as it was recorded refuses nothing: the data is kept."""

    table = (GUARDED_TRACKED if kept == "Prohibit rebuild" else TRACKED)[engine]
    before = held(life, table)
    life.edit(table.path, table.write(tracked=True, edited=True))

    step = life.build(**({} if table.protected else {"no_rebuild": [table.qualified]}))

    assert step.error is None and step.result.succeeded, step.statuses
    assert life.content(table.target, "tables", table.qualified) == "loaded"
    assert before["content"] == "loaded"
    assert recorded(life, table) is True
    assert life.clustering(table.identity) == DELETE_DATETIME[engine]


# --- a Table that is rebuilt ----------------------------------------------------------


@weaver_test()
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("switch", SWITCHES)
def test_a_table_that_is_not_kept_is_rebuilt_as_its_document_now_declares(
    life, engine, switch
):
    plain, _guarded, tracked = SWITCHES[switch]
    table = plain[engine]
    life.edit(table.path, table.write(tracked=tracked))

    step = life.build()

    assert step.error is None and step.result.succeeded, step.statuses
    # Dropped and created: its rows went, ended rows among them, and it is
    # set to load from the start.
    assert life.content(table.target, "tables", table.qualified) == "empty"
    assert is_sentinel(life.status(table.identity)[1])
    clustered = DELETE_DATETIME[engine] if tracked else None
    assert created_clustered(step, table) == clustered
    assert life.clustering(table.identity) == clustered
    assert recorded(life, table) == (True if tracked else None)
    assert not work(life.build())
