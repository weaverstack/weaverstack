"""What the ``Track changes`` Fabric journey is held to, checked without a tenant.

The journey (``support.track_changes_journey``) asserts in Fabric that a
tracked Table's rows are whole versions of its keys. These tests hold that
check to rows it must refuse, and the journey's project to the one difference
its twins are meant to have.
"""

from __future__ import annotations

import pytest
from support import track_changes_journey as journey
from support.weaver_test import weaver_test

from weaver.declaration import parse_item_repository
from weaver.declaration.model import LAKEHOUSE, WAREHOUSE
from weaver.declaration.source import read_source_document
from weaver.etl import runtime_artefacts
from weaver.runtime.load_contract import LoadContract
from weaver.store import Location

LIVE = journey.LIVE
T1, T2, T3 = (f"2026-01-0{day} 00:00:00.000000" for day in (1, 2, 3))

#: Key 1 untouched, key 2 changed at T2, key 3 removed at T2 and back at T3.
ROWS = [
    [1, "R1", 10, 101, T1, T1, LIVE],
    [2, "R2", 20, 102, T1, T1, T2],
    [2, "R2", 99, 104, T1, T2, LIVE],
    [3, "R3", 30, 103, T1, T1, T2],
    [3, "R3", 30, 105, T3, T3, LIVE],
]


def _with(index, **changed):
    places = {"identity": 3, "inserted": 4, "updated": 5, "deleted": 6}
    rows = [list(row) for row in ROWS]
    for name, value in changed.items():
        rows[index][places[name]] = value
    return rows


@weaver_test()
def test_whole_versions_pass():
    journey.assert_row_model(ROWS, ended=2)


@weaver_test()
@pytest.mark.parametrize(
    "rows, ended",
    [
        pytest.param(_with(1, deleted=LIVE), 1, id="two current rows for a key"),
        pytest.param(_with(1, deleted=T1), 2, id="an empty version"),
        pytest.param(_with(1, deleted=T3), 2, id="versions that overlap"),
        pytest.param(_with(2, inserted=T2), 2, id="a changed key reinserted"),
        pytest.param(_with(4, inserted=T1), 2, id="a returned key backdated"),
        pytest.param(_with(4, identity=103), 2, id="an identity value reused"),
        pytest.param(ROWS, 3, id="an ended row unaccounted for"),
    ],
)
def test_broken_versions_are_refused(rows, ended):
    with pytest.raises(AssertionError):
        journey.assert_row_model(rows, ended=ended)


@weaver_test()
@pytest.mark.parametrize(
    "item_type, filename, written, names, incremental",
    [
        (LAKEHOUSE, "{schema}__{name}.py", journey._lake_table, journey.PAIR, False),
        (
            LAKEHOUSE,
            "{schema}__{name}.py",
            journey._lake_window,
            journey.WINDOW_PAIR,
            True,
        ),
        (WAREHOUSE, "{schema}.{name}.sql", journey._house_table, journey.PAIR, True),
    ],
)
def test_the_twins_differ_by_the_header_alone(
    item_type, filename, written, names, incremental
):
    def read(name, tracked):
        text = written(name, tracked)
        named = filename.format(schema=journey.SCHEMA, name=name)
        return text, read_source_document(named, text.encode(), item_type).document

    kept, twinned = names
    tracked_text, tracked = read(kept, True)
    twin_text, twin = read(twinned, False)
    assert tracked.tracked and not twin.tracked
    assert (
        tracked_text.replace("Track changes: true\n\n", "").replace(kept, twinned)
        == twin_text
    )
    # An incremental pair declares a unique key, so its load looks for the
    # key's holder in the target.
    for document in (tracked, twin):
        contract = LoadContract.from_document(document)
        assert contract.checks_merge_uniqueness is incremental
        assert contract.unique_keys == ((("Amount",),) if incremental else ())


@weaver_test()
def test_every_table_of_the_project_renders_its_load(tmp_path):
    journey.write_project(tmp_path)
    repository = parse_item_repository(Location(str(tmp_path)))
    loads = [a for a in runtime_artefacts(repository) if a.role == "load"]
    assert len(loads) == 7


@weaver_test()
def test_the_refused_step_turns_on_which_rows_are_counted():
    current = len(journey.STATES["4"])
    held = current + journey.ENDED["4"]
    removed = len(journey.REFUSED)
    assert removed * 100 / current > journey.DELETE_LIMIT > removed * 100 / held
    assert current >= journey.STABILITY_ROWS


@weaver_test()
def test_the_third_load_gives_a_key_an_amount_only_an_ended_row_holds():
    """Without the current-row filter this is a merge conflict.

    An incremental load is refused where a row it writes takes a unique key
    that another key's row holds and is not giving up. The amount was given up
    by another key one load earlier, so a tracked table holds it in an ended
    row alone, and that key is no part of the third load.
    """

    second, third = journey.STATES["2"], journey.STATES["3"]
    amount = third[journey.RETAKES][1]
    assert amount == journey.STATES["1"][journey.CHANGED][1]
    assert amount not in [held[1] for held in second.values()]
    assert [key for key, held in third.items() if held[1] == amount] == [
        journey.RETAKES
    ]
    assert third[journey.CHANGED] == second[journey.CHANGED]
    # Every amount stays unique among the rows a load proposes.
    for state in journey.STATES.values():
        amounts = [held[1] for held in state.values()]
        assert len(set(amounts)) == len(amounts)
