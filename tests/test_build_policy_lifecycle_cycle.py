"""Builds in sequence under ``rebuild``, ``no_impact`` and a build policy.

The generated matrix in :mod:`test_build_impact_lifecycle_cycle` drives each
object alone. These cases drive the shapes, protections, confirmations and
policy records that need more than one object or more than one Build, over
the same estate, through the public ``weaver.build`` and the command line.
Expectations are written out by hand from the rules; nothing here asks the
planner what it would do.
"""

from __future__ import annotations

import json

import pytest
from support.build_lifecycle import is_sentinel
from support.weaver_test import weaver_test
from test_build_impact_lifecycle_cycle import (
    NODES,
    SALES,
    assert_outcome,
    assert_previewed,
    assert_settled,
    change,
    fresh,
    object_actions,
    settle,
    snapshot,
)

from weaver.catalogue.tables import BUILD_POLICY


@pytest.fixture(scope="module")
def settled(tmp_path_factory):
    return settle(tmp_path_factory)


@pytest.fixture
def life(settled, tmp_path, monkeypatch):
    return fresh(settled, tmp_path, monkeypatch)


#: The objects ``A`` reaches, beside the ones a case names.
A_REACH = ("B", "C", "WSum", "WLive", "Back")


def name(short: str) -> str:
    return NODES[short].name


def names(*shorts: str) -> list[str]:
    return [name(short) for short in shorts]


def identity(short: str) -> str:
    return NODES[short].identity


def policy_rows(life) -> list[dict]:
    return life.table_rows(BUILD_POLICY.name)


def write_policy(tmp_path, text: str, filename: str = "policy.yml"):
    path = tmp_path / filename
    path.write_text(text, encoding="utf-8")
    return str(path)


def refused_before_work(step, *fragments: str) -> None:
    assert step.error is not None
    assert not step.calls, step.calls
    for fragment in fragments:
        assert fragment in str(step.error), (fragment, str(step.error))


# --- shapes -------------------------------------------------------------------


@weaver_test()
def test_a_cut_on_one_side_of_a_diamond_stops_only_that_path(life):
    change(life, "Root")
    preview = life.build(dry_run=True, no_impact=[name("Left")])
    assert_previewed(
        preview,
        reasons={"Root": "changed", "Right": "impact from", "Join": "impact from"},
        kept={"Left": "--no-impact"},
    )
    before = snapshot(life)
    step = life.build(no_impact=[name("Left")])
    assert_outcome(life, before, step, rebuilt=("Root", "Right", "Join"))
    assert_settled(life)


@weaver_test()
def test_a_cut_mid_chain_keeps_everything_beneath_it_on_that_path(life):
    change(life, "A")
    before = snapshot(life)
    step = life.build(no_impact=[name("B")])
    assert_outcome(
        life,
        before,
        step,
        rebuilt=("A", "WSum", "WLive", "Back"),
        refreshed=("Portable", "Echo"),
    )
    assert_settled(life)


@weaver_test()
def test_a_cut_in_another_item_stops_impact_there(life):
    change(life, "A")
    preview = life.build(dry_run=True, no_impact=[name("WSum")])
    assert_previewed(
        preview,
        reasons={"A": "changed", "B": "impact from"},
        kept={"WSum": "--no-impact"},
    )
    before = snapshot(life)
    step = life.build(no_impact=[name("WSum")])
    assert_outcome(life, before, step, rebuilt=("A", "B", "C"), refreshed=("Portable",))
    assert_settled(life)


@weaver_test()
def test_a_multi_match_cut_keeps_every_object_it_names(life):
    change(life, "Root")
    before = snapshot(life)
    step = life.build(no_impact=[r"Sales\.(Left|Right)"])
    assert_outcome(life, before, step, rebuilt=("Root",))
    assert_settled(life)


@weaver_test()
def test_a_multi_match_rebuild_rebuilds_each_and_their_readers(life):
    before = snapshot(life)
    step = life.build(rebuild=[r"Sales\.(Left|Right)"])
    assert_outcome(life, before, step, rebuilt=("Left", "Right", "Join"))
    assert_settled(life)


@weaver_test()
def test_rebuild_and_no_impact_on_different_objects_combine(life):
    before = snapshot(life)
    step = life.build(rebuild=[name("A")], no_impact=[name("WSum"), name("B")])
    assert_outcome(life, before, step, rebuilt=("A",), refreshed=("Portable",))
    assert_settled(life)


# --- what a rebuild or a cut may name --------------------------------------------------


@weaver_test()
@pytest.mark.parametrize("option", ["rebuild", "no_impact"])
def test_a_pattern_that_names_nothing_is_refused_before_any_work(life, option):
    before = snapshot(life)
    step = life.build(**{option: [r"Sales\.Nothing"]})
    flag = "--rebuild" if option == "rebuild" else "--no-impact"
    refused_before_work(step, flag, r"Sales\.Nothing")
    assert snapshot(life) == before


@weaver_test()
@pytest.mark.parametrize("option", ["rebuild", "no_impact"])
def test_a_name_outside_the_selected_items_is_refused(life, option):
    step = life.build(items=[SALES], **{option: [name("WSum")]})
    refused_before_work(step, "no object in the selected items", "Sales.WSum")


@weaver_test()
def test_an_area_qualified_name_selects_the_folder(life):
    before = snapshot(life)
    step = life.build(rebuild=["Files/Raw.Drops"])
    assert_outcome(life, before, step, rebuilt=("Drops",))


# --- Prohibit rebuild ---------------------------------------------------------------


@weaver_test()
def test_a_changed_prohibit_rebuild_object_keeps_its_data(life):
    """Its new definition is certified over the data it holds, as before."""

    change(life, "Guard")
    preview = life.build(dry_run=True)
    assert_previewed(preview, kept={"Guard": "Prohibit rebuild"})
    before = snapshot(life)
    step = life.build()
    assert step.error is None and step.result.succeeded, step.statuses
    guard = NODES["Guard"]
    assert life.content(guard.target, guard.area, guard.name) == "loaded"
    assert life.status(guard.identity) == before.status["Guard"]
    assert not object_actions(step, "Guard")
    assert not step.dropped
    p3 = NODES["P3"]
    assert life.registered(p3.identity) == before.registry["P3"]
    assert life.content(p3.target, p3.area, p3.name) == "loaded"


@weaver_test()
def test_rebuild_overrides_prohibit_rebuild_once(life):
    preview = life.build(dry_run=True, rebuild=[name("Guard")])
    assert "Prohibit rebuild; --rebuild" in str(preview.result)
    before = snapshot(life)
    step = life.build(rebuild=[name("Guard")], answer=True)
    assert step.asked == [(identity("Guard"),)]
    assert_outcome(life, before, step, rebuilt=("Guard", "P3"))
    life.load()

    # Protected again: impact from its source keeps it, and its reader.
    change(life, "P1")
    before = snapshot(life)
    again = life.build(answer=False)
    assert not again.asked
    assert_outcome(life, before, again, rebuilt=("P1",))


@weaver_test()
def test_rebuild_and_no_impact_on_one_protected_object_rebuild_it_alone(life):
    before = snapshot(life)
    step = life.build(rebuild=[name("Kept")], no_impact=[name("Kept")], answer=True)
    assert step.asked == [(identity("Kept"),)]
    assert_outcome(life, before, step, rebuilt=("Kept",))
    assert_settled(life)


@weaver_test()
def test_a_protected_warehouse_table_is_overridden_like_any_other(life):
    before = snapshot(life)
    step = life.build(rebuild=[name("WGuard")], answer=True)
    assert step.asked == [(identity("WGuard"),)]
    assert_outcome(life, before, step, rebuilt=("WGuard", "WTail"))


# --- confirmation -------------------------------------------------------------------


@weaver_test()
def test_declining_the_override_changes_nothing(life):
    before = snapshot(life)
    step = life.build(rebuild=[name("Guard")], answer=False)
    assert step.asked == [(identity("Guard"),)]
    refused_before_work(step, "Cancelled")
    assert snapshot(life) == before


@weaver_test()
def test_an_ordinary_rebuild_asks_nothing(life):
    before = snapshot(life)
    step = life.build(rebuild=[name("A")], answer=False)
    assert not step.asked
    assert_outcome(
        life, before, step, rebuilt=("A", *A_REACH), refreshed=("Portable", "Echo")
    )


@weaver_test()
def test_a_dry_run_never_asks(life):
    def refuse(_objects):
        raise AssertionError("a dry run asked")

    step = life.build(dry_run=True, rebuild=[name("Guard")], confirm=refuse)
    assert step.error is None, step.error
    assert not step.calls


@weaver_test()
@pytest.mark.parametrize(
    "arguments, answer, proceeds",
    [
        (["--non-interactive"], None, False),
        (["--non-interactive", "--yes"], None, True),
        ([], True, True),
        ([], False, False),
        (["--json"], None, False),
        (["--dry-run", "--non-interactive"], None, None),
    ],
    ids=["non-interactive", "yes", "accept", "decline", "json", "dry-run"],
)
def test_the_command_line_asks_or_requires_yes(life, arguments, answer, proceeds):
    before = snapshot(life)
    step = life.build(cli=["--rebuild", name("Guard"), *arguments], answer=answer)
    output = step.cli["stdout"] + step.cli["stderr"]
    if proceeds is None:
        assert step.cli["code"] == 0, output
        assert not step.calls
        assert "Prohibit rebuild; --rebuild" in output
        return
    if proceeds:
        assert step.cli["code"] == 0, output
        assert_outcome(life, before, step, rebuilt=("Guard", "P3"))
        return
    assert step.cli["code"] != 0
    assert not step.calls
    assert snapshot(life) == before
    if answer is None:
        assert "Confirmation required" in output and "Sales.Guard" in output
    else:
        assert "Cancelled" in output


# --- a borrowed mirror --------------------------------------------------------------


def borrow(life, short: str) -> None:
    """Record ``short`` as borrowed from a source estate, as Mirror leaves it."""

    from weaver.catalogue.tables import MIRROR
    from weaver.declaration.model import WeaverItemId

    node = NODES[short]
    item = WeaverItemId("Lakehouse", "Sales")
    schema, object_name = node.name.split(".")
    life.rows.setdefault(item, {}).setdefault(MIRROR.name, []).append(
        {
            "item_type": "Lakehouse",
            "item_name": "Sales",
            "schema_name": schema,
            "object_name": object_name,
            "source_workspace_name": "Source",
            "source_target_name": "Sales_Source",
            "source_schema_name": schema,
            "source_object_name": object_name,
            "physical_type": "table",
        }
    )
    held = life.physical.setdefault(node.target, {})
    held.setdefault("shortcut_tables", set()).add(node.name)
    life.contents.pop((node.target, node.area, node.name.casefold()), None)


@weaver_test()
def test_a_borrowed_protected_object_is_materialised_without_asking(life):
    borrow(life, "Kept")
    change(life, "Kept")
    step = life.build(answer=False)
    assert not step.asked
    assert step.error is None, step.error
    assert step.result.succeeded, step.statuses
    assert f"materialise-{identity('Kept').replace('/', '--')}" in step.calls
    assert life.content(NODES["Kept"].target, "tables", name("Kept")) == "copied"
    assert life.content(NODES["KeptChild"].target, "tables", name("KeptChild")) == (
        "empty"
    )
    assert not life.table_rows("Mirror")


@weaver_test()
def test_an_unchanged_borrowed_object_stays_borrowed(life):
    borrow(life, "Kept")
    step = life.build(no_impact=[name("Kept")], answer=False)
    assert step.error is None, step.error
    assert not object_actions(step, "Kept")
    assert life.table_rows("Mirror")


# --- the build policy ---------------------------------------------------------------


def policy_text(policy_id: str, *, rebuild=(), no_impact=()) -> str:
    lines = [f"id: {policy_id}"]
    for key, values in (("rebuild", rebuild), ("no_impact", no_impact)):
        if values:
            lines.append(f"{key}:")
            lines.extend(f"  - '{value}'" for value in values)
    return "\n".join(lines) + "\n"


def recorded(life) -> set[tuple[str, str, str, str]]:
    return {
        (row["policy_id"], row["entry_kind"], row["entry_pattern"], row["object_name"])
        for row in policy_rows(life)
    }


@weaver_test()
def test_a_policy_applies_once_and_is_recorded_per_entry(life, tmp_path):
    path = write_policy(
        tmp_path,
        policy_text("release-1", rebuild=[r"Sales\.Solo"], no_impact=[r"Sales\.B"]),
    )
    change(life, "A")

    preview = life.build(dry_run=True, build_policy=path)
    text = str(preview.result)
    assert "Build policy release-1: rebuild 'Sales\\.Solo' rebuilds Sales.Solo" in text
    assert "Build policy release-1: no_impact 'Sales\\.B' stops impact at" in text
    assert not policy_rows(life)

    before = snapshot(life)
    first = life.build(build_policy=path)
    assert_outcome(
        life,
        before,
        first,
        rebuilt=("Solo", "A", "WSum", "WLive", "Back"),
        refreshed=("Portable", "Echo"),
    )
    assert recorded(life) == {
        ("release-1", "rebuild", r"Sales\.Solo", "Solo"),
        ("release-1", "no_impact", r"Sales\.B", "B"),
    }
    rows = policy_rows(life)
    assert {row["applied_datetime"] for row in rows} == {first.instant}
    assert all(row["workflow_id"] for row in rows)
    assert len({row["policy_signature"] for row in rows}) == 1

    life.load()

    # Passed again on the next deployment, it does nothing.
    rerun = life.build(dry_run=True, build_policy=path)
    text = str(rerun.result)
    assert text.count("already applied on") == 2, text
    built = {str(each) for each in rerun.selection.selected_for_build}
    assert not built & {node.identity for node in NODES.values()}
    before = snapshot(life)
    again = life.build(build_policy=path)
    assert_outcome(life, before, again)
    assert len(policy_rows(life)) == 2


@weaver_test()
def test_a_policy_edited_under_the_same_id_is_refused(life, tmp_path):
    path = write_policy(tmp_path, policy_text("release-1", rebuild=[r"Sales\.Solo"]))
    assert life.build(build_policy=path).error is None
    edited = write_policy(
        tmp_path, policy_text("release-1", rebuild=[r"Sales\.A"]), "edited.yml"
    )
    before = snapshot(life)
    step = life.build(build_policy=edited)
    refused_before_work(step, "release-1", "different entries", "new id")
    assert snapshot(life) == before


@weaver_test()
def test_a_new_policy_id_applies_again(life, tmp_path):
    first = write_policy(tmp_path, policy_text("release-1", rebuild=[r"Sales\.Solo"]))
    life.build(build_policy=first)
    life.load()
    second = write_policy(
        tmp_path, policy_text("release-2", rebuild=[r"Sales\.Solo"]), "second.yml"
    )
    before = snapshot(life)
    step = life.build(build_policy=second)
    assert_outcome(life, before, step, rebuilt=("Solo",))
    assert {row[0] for row in recorded(life)} == {"release-1", "release-2"}


@weaver_test()
def test_a_partly_failed_policy_reruns_only_what_did_not_apply(life, tmp_path):
    path = write_policy(
        tmp_path, policy_text("release-1", rebuild=[r"Sales\.Solo", r"Sales\.Base"])
    )
    slug = identity("Solo").replace("/", "--")
    failed = life.build(
        build_policy=path, fail=lambda action: action == f"object-{slug}"
    )
    assert failed.error is None
    assert not failed.result.succeeded
    assert recorded(life) == {("release-1", "rebuild", r"Sales\.Base", "Base")}

    rerun = life.build(dry_run=True, build_policy=path)
    text = str(rerun.result)
    assert "rebuild 'Sales\\.Base' already applied on" in text
    assert "rebuild 'Sales\\.Solo' rebuilds Sales.Solo" in text

    # Neither was certified, with publication blocked, so the rerun builds
    # both as uncertified objects; only Solo's entry is still to record.
    step = life.build(build_policy=path)
    assert step.error is None and step.result.succeeded, step.statuses
    assert object_actions(step, "Solo")
    assert recorded(life) == {
        ("release-1", "rebuild", r"Sales\.Base", "Base"),
        ("release-1", "rebuild", r"Sales\.Solo", "Solo"),
    }


@weaver_test()
def test_a_cut_is_recorded_only_once_the_build_publishes(life, tmp_path):
    path = write_policy(tmp_path, policy_text("release-1", no_impact=[r"Sales\.B"]))
    change(life, "A")
    slug = identity("WSum").replace("/", "--")
    failed = life.build(build_policy=path, fail=lambda action: action.endswith(slug))
    assert not failed.result.succeeded
    assert not policy_rows(life)


@weaver_test()
def test_policy_entries_and_flags_combine_and_only_the_policy_is_recorded(
    life, tmp_path
):
    path = write_policy(tmp_path, policy_text("release-1", rebuild=[r"Sales\.Solo"]))
    before = snapshot(life)
    step = life.build(build_policy=path, rebuild=[name("Root")])
    assert_outcome(
        life, before, step, rebuilt=("Solo", "Root", "Left", "Right", "Join")
    )
    assert recorded(life) == {("release-1", "rebuild", r"Sales\.Solo", "Solo")}


@weaver_test()
def test_a_policy_overriding_prohibit_rebuild_asks_like_the_flag(life, tmp_path):
    path = write_policy(tmp_path, policy_text("release-1", rebuild=[r"Sales\.Kept"]))
    declined = life.build(build_policy=path, answer=False)
    refused_before_work(declined, "Cancelled")
    assert not policy_rows(life)
    accepted = life.build(build_policy=path, answer=True)
    assert accepted.asked == [(identity("Kept"),)]
    assert recorded(life) == {("release-1", "rebuild", r"Sales\.Kept", "Kept")}
    again = life.build(build_policy=path, answer=False)
    assert not again.asked and again.error is None


@weaver_test()
@pytest.mark.parametrize(
    "text, fragment",
    [
        ("rebuild: ['Sales\\.A']\n", "needs an id"),
        ("id: release-1\n", "names nothing"),
        ("id: release-1\nrebuild: []\n", "names nothing"),
        ("id: release-1\nrebuild: ['Sales\\.A']\nimpact: []\n", "unknown keys"),
        ("id: release-1\nrebuild: 'Sales\\.A'\n", "must be a list"),
        ("id: release-1\nrebuild: ['(']\n", "not a valid regular expression"),
        ("id: [release\n", "not valid YAML"),
        ("id: release-1\nrebuild: ['Sales\\.Nothing']\n", "no object"),
    ],
    ids=[
        "no-id",
        "empty",
        "empty-list",
        "unknown-key",
        "not-a-list",
        "bad-pattern",
        "bad-yaml",
        "no-match",
    ],
)
def test_an_invalid_policy_is_refused_before_any_work(life, tmp_path, text, fragment):
    path = write_policy(tmp_path, text)
    before = snapshot(life)
    step = life.build(build_policy=path)
    refused_before_work(step, fragment)
    assert snapshot(life) == before


@weaver_test()
def test_a_policy_given_as_a_mapping_matches_the_file(life, tmp_path):
    mapping = {"id": "release-1", "rebuild": [r"Sales\.Solo"]}
    path = write_policy(tmp_path, policy_text("release-1", rebuild=[r"Sales\.Solo"]))
    from_mapping = life.build(dry_run=True, build_policy=mapping)
    from_file = life.build(dry_run=True, build_policy=path)
    assert from_mapping.result.preview.to_mapping() == (
        from_file.result.preview.to_mapping()
    )


@weaver_test()
def test_a_catalogue_older_than_the_record_table_gains_it(life, tmp_path):
    from support.build_lifecycle import CATALOGUE_TARGET

    tables = life.physical[CATALOGUE_TARGET]["tables"]
    tables.discard(f"_.{BUILD_POLICY.name}")
    for each in life.rows.values():
        each.pop(BUILD_POLICY.name, None)
    path = write_policy(tmp_path, policy_text("release-1", rebuild=[r"Sales\.Solo"]))
    step = life.build(build_policy=path)
    assert step.error is None and step.result.succeeded, step.statuses
    created = [call for call in step.calls if call.endswith(f"_.{BUILD_POLICY.name}")]
    written = [call for call in step.calls if "build-policy" in call]
    assert created and written
    assert step.calls.index(created[0]) < step.calls.index(written[0])
    assert recorded(life) == {("release-1", "rebuild", r"Sales\.Solo", "Solo")}


@weaver_test()
def test_a_bundle_records_its_policy_when_it_is_installed(life, tmp_path):
    path = write_policy(tmp_path, policy_text("release-1", rebuild=[r"Sales\.Kept"]))
    bundle = tmp_path / "bundle"
    written = life.build(
        build_policy=path, bundle_only=True, bundle_path=str(bundle), answer=True
    )
    assert written.error is None, written.error
    assert written.asked == [(identity("Kept"),)]
    assert not written.calls and not policy_rows(life)

    before = snapshot(life)
    installed = life.install(bundle)
    assert installed.error is None, installed.error
    assert_outcome(life, before, installed, rebuilt=("Kept", "KeptChild"))
    assert recorded(life) == {("release-1", "rebuild", r"Sales\.Kept", "Kept")}


@weaver_test()
def test_a_declined_bundle_is_not_written(life, tmp_path):
    bundle = tmp_path / "bundle"
    step = life.build(
        rebuild=[name("Kept")], bundle_only=True, bundle_path=str(bundle), answer=False
    )
    refused_before_work(step, "Cancelled")
    assert not bundle.exists()


# --- parity ---------------------------------------------------------------------------


PARITY = {
    "rebuild-protected": (["--rebuild", "Sales.Guard"], {"rebuild": ["Sales.Guard"]}),
    "cut": (["--no-impact", "Sales.B"], {"no_impact": ["Sales.B"]}),
    "both": (
        ["--rebuild", "Sales.A", "--no-impact", "Sales.WSum"],
        {"rebuild": ["Sales.A"], "no_impact": ["Sales.WSum"]},
    ),
}


@weaver_test()
@pytest.mark.parametrize("case", list(PARITY))
def test_the_command_line_and_python_build_alike(life, case, settled):
    import copy

    flags, options = PARITY[case]
    change(life, "A")
    python = life.build(**options, answer=True)
    python_state = copy.deepcopy((life.rows, life.contents))

    life.rows, life.physical, life.contents = copy.deepcopy(settled)
    command = life.build(cli=[*flags, "--yes"])
    assert command.cli["code"] == 0, command.cli
    assert sorted(command.calls) == sorted(python.calls)
    assert command.envelope == python.envelope
    assert life.contents == python_state[1]

    def certified(rows):
        return {
            str(item): sorted(
                (row["schema_name"], row["object_name"]) for row in tables["Registry"]
            )
            for item, tables in rows.items()
            if "Registry" in tables
        }

    assert certified(life.rows) == certified(python_state[0])


@weaver_test()
def test_the_dry_run_text_and_json_say_the_same(life, tmp_path):
    path = write_policy(tmp_path, policy_text("release-1", no_impact=[r"Sales\.B"]))
    change(life, "Root")
    arguments = ["--dry-run", "--rebuild", "Sales.Guard", "--build-policy", path]
    text = life.build(cli=arguments).cli
    data = life.build(cli=[*arguments, "--json"]).cli
    assert text["code"] == 0 and data["code"] == 0, (text, data)
    preview = json.loads(data["stdout"])
    effects = preview["preview"]["effects"]
    for effect in effects:
        if effect.get("reason"):
            assert effect["reason"] in text["stdout"], effect
    reasons = {effect["name"]: effect.get("reason") for effect in effects}
    assert reasons["Sales.Guard"] == "--rebuild"
    assert reasons["Sales.Root"] == "changed"
    assert "impact from Sales.Root" in reasons["Sales.Join"]
    directives = preview["preview"]["directives"]
    assert any(
        entry.get("policy") == "release-1" and entry.get("kind") == "no_impact"
        for entry in directives
    ), directives
    assert "Build policy release-1: no_impact" in text["stdout"]


@weaver_test()
def test_a_load_after_a_rebuild_finds_reset_run_state(life):
    life.build(rebuild=[name("A")])
    result, bookmark = life.status(identity("A"))
    assert result == "pending" and is_sentinel(bookmark)
    result, bookmark = life.status(identity("Solo"))
    assert result != "pending" and not is_sentinel(bookmark)
