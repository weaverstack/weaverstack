"""What the ``Track changes`` Fabric journey is held to, checked without a tenant.

The journey (``support.track_changes_journey``) asserts in Fabric that a
tracked Table's rows are whole versions of its keys. These tests hold that
check to rows it must refuse, and the journey's project to the one difference
its twins are meant to have. They hold its seventh step, which switches the
twins on with their data kept, to the plan the journey reads its Build by.
"""

from __future__ import annotations

import pytest
from support import track_changes_journey as journey
from support.build_lifecycle import Lifecycle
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


def _project(root, **written) -> dict[str, str]:
    journey.write_project(root, **written)
    return {
        str(path.relative_to(root)): path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


@weaver_test()
def test_switching_the_twins_on_changes_their_header_alone(tmp_path):
    before = _project(tmp_path / "before")
    after = _project(tmp_path / "after", switched=True)
    changed = {path for path in before if before[path] != after[path]}

    assert before.keys() == after.keys()
    assert changed == {
        f"{journey.LAKE}/Tables/{journey.SCHEMA}__{journey.TWIN}.py",
        f"{journey.LAKE}/Tables/{journey.SCHEMA}__{journey.WINDOW_TWIN}.py",
        f"{journey.HOUSE}/{journey.SCHEMA}.{journey.TWIN}.sql",
    }
    for path in changed:
        assert after[path].replace("Track changes: true\n\n", "") == before[path]
    # No twin states a Cluster by, so each takes the tracked default.
    assert not [path for path, text in after.items() if "Cluster by" in text]


@weaver_test()
def test_the_seventh_step_keys_the_warehouse_twin_and_creates_nothing(
    tmp_path, monkeypatch
):
    """The actions the journey reads its seventh Build by, planned without a tenant."""

    targets = {journey.LAKE: "Sales_LH", journey.HOUSE: "Reporting_WH"}
    life = Lifecycle(
        tmp_path / "repo", _project(tmp_path / "before"), monkeypatch, targets=targets
    )
    first = life.build()
    assert first.error is None and first.result.succeeded, first.statuses
    life.load()
    assert life.build().result.succeeded

    for path, text in _project(tmp_path / "after", switched=True).items():
        life.edit(path, text)
    step = life.build(no_rebuild=list(journey.NO_REBUILD))

    assert step.error is None and step.result.succeeded, step.statuses
    ids = [
        action.id
        for _, _, action in step.plan.actions()
        if action.executor != "completion_gate"
    ]
    house = f"{journey.HOUSE}/{journey.SCHEMA}.{journey.TWIN}".replace("/", "--")
    assert [name for name in ids if name.startswith("key-")] == [f"key-{house}"]
    assert not [name for name in ids if name.startswith("object-")]
    assert sorted(name for name in ids if name.startswith("cluster-")) == sorted(
        f"cluster-{name}".replace("/", "--") for name in journey.NO_REBUILD
    )


@weaver_test()
def test_the_eighth_load_is_one_change_one_removal_and_one_new_key():
    before, after = journey.STATES[journey.SWITCH], journey.STATES[journey.AFTER]
    assert before == journey.STATES["6"]
    assert sorted(set(before) - set(after)) == [journey.REMOVED_AGAIN]
    assert sorted(set(after) - set(before)) == [journey.ADDED_AGAIN]
    assert [key for key in before if key in after and before[key] != after[key]] == [
        journey.CHANGED_AGAIN
    ]
    assert journey.COUNTS[journey.AFTER] == [1, 1, 1]
    # Nothing earlier touched the keys it changes and removes, so each twin
    # holds them in the one row its reload wrote.
    earlier = (journey.CHANGED, journey.REMOVED, journey.RETAKES, *journey.REFUSED)
    assert not {journey.CHANGED_AGAIN, journey.REMOVED_AGAIN} & set(earlier)
    assert 100 / len(before) < journey.DELETE_LIMIT
    assert len(before) >= journey.STABILITY_ROWS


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
