"""Every dry-run plan reads the same way: heading, items, totals, closing lines.

Commands give :func:`weaver.dry_run.render_plan` a plain structure; these tests
hold the frame each command's ``summary()`` reuses.
"""

import re

from support.weaver_test import weaver_test

from weaver.dry_run import (
    CLOSING,
    CONSEQUENCES,
    CREATED,
    DROPPED_DATA,
    DROPPED_DEFINITION,
    KEPT,
    NAME_LIMIT,
    PRUNED,
    UPDATED,
    capped,
    render_plan,
)


def plan(**extra):
    return {"command": "Wipe", "workspace": "Demo", "items": [], **extra}


@weaver_test()
def test_heading_names_the_command_and_workspace():
    assert render_plan(plan()).splitlines()[0] == (
        "Wipe plan (dry run) — Workspace Demo"
    )
    assert render_plan(plan(workspace=None)).splitlines()[0] == "Wipe plan (dry run)"


@weaver_test()
def test_items_group_by_logical_and_physical_name_in_vocabulary_order():
    text = render_plan(
        plan(
            items=[
                {
                    "item": "Lakehouse/Sales",
                    "target": "Sales_LH",
                    "groups": [
                        {"consequence": UPDATED, "kind": "view", "names": ["V"]},
                        {
                            "consequence": DROPPED_DATA,
                            "kind": "table",
                            "detail": "emptied; definition kept",
                            "names": ["A", "B"],
                        },
                    ],
                },
                {"item": None, "target": "Reporting_WH", "groups": []},
                {"item": "Warehouse/Same", "target": "Warehouse/Same", "groups": []},
            ]
        )
    )
    assert (
        "\nLakehouse/Sales → Sales_LH\n"
        "  Drop, data lost\n"
        "    2 tables, emptied; definition kept\n"
        "      A\n"
        "      B\n"
        "  Update\n"
        "    1 view\n"
        "      V\n"
    ) in text
    assert "\nReporting_WH\n" in text and "\nWarehouse/Same\n" in text


@weaver_test()
def test_a_group_may_carry_only_a_count():
    text = render_plan(
        plan(
            items=[
                {
                    "item": None,
                    "target": "T",
                    "groups": [{"consequence": KEPT, "kind": "table", "count": 7}],
                }
            ]
        )
    )
    assert "  Keep\n    7 tables\n" in text


@weaver_test()
def test_names_are_capped_after_the_count():
    names = [f"N{n:02d}" for n in range(NAME_LIMIT + 4)]
    assert capped(names) == [*names[:NAME_LIMIT], "and 4 more"]
    assert capped(names[:NAME_LIMIT]) == names[:NAME_LIMIT]
    text = render_plan(
        plan(
            items=[
                {
                    "item": None,
                    "target": "T",
                    "groups": [
                        {"consequence": CREATED, "kind": "file", "names": names}
                    ],
                }
            ]
        )
    )
    assert f"    {NAME_LIMIT + 4} files\n      N00\n" in text
    assert f"N{NAME_LIMIT:02d}" not in text and "      and 4 more" in text


@weaver_test()
def test_a_count_beyond_the_names_listed_says_how_many_more():
    assert capped(["A", "B"], count=5) == ["A", "B", "and 3 more"]
    assert capped(["A", "B"], count=2) == ["A", "B"]
    text = render_plan(
        plan(
            items=[
                {
                    "item": None,
                    "target": "T",
                    "groups": [
                        {
                            "consequence": CREATED,
                            "kind": "table",
                            "count": 12,
                            "names": ["A", "B"],
                        }
                    ],
                }
            ]
        )
    )
    assert "    12 tables\n      A\n      B\n      and 10 more\n" in text


@weaver_test()
def test_prune_is_its_own_consequence_between_drop_and_create():
    assert CONSEQUENCES[PRUNED] == "Prune"
    order = list(CONSEQUENCES)
    assert order.index(DROPPED_DEFINITION) < order.index(PRUNED)
    assert order.index(PRUNED) < order.index(CREATED)


@weaver_test()
def test_warnings_totals_notes_next_action_then_closing_lines():
    text = render_plan(
        plan(
            items=[{"item": None, "target": "T", "groups": []}],
            warnings=["The Lakehouse and all its data are deleted."],
            totals={UPDATED: 22, DROPPED_DATA: 4, CREATED: 0},
            notes=["24 objects left out (unchanged or not selected)."],
            next="Run weaver wipe without --dry-run to apply this plan.",
        )
    )
    assert text.endswith(
        "\nThe Lakehouse and all its data are deleted.\n"
        "\nTotals\n"
        "  Drop, data lost      4\n"
        "  Update              22\n"
        "\n24 objects left out (unchanged or not selected).\n"
        "\nRun weaver wipe without --dry-run to apply this plan.\n"
        "Nothing was changed.\n"
        "--json gives every action."
    )


@weaver_test()
def test_an_empty_plan_says_so_and_still_closes():
    text = render_plan(plan(empty="No changes."))
    assert text == (
        "Wipe plan (dry run) — Workspace Demo\n\nNo changes.\n\n" + "\n".join(CLOSING)
    )


@weaver_test()
def test_vocabulary_is_sentence_case_and_plans_carry_no_result_words():
    for label in CONSEQUENCES.values():
        assert label[0].isupper() and not re.search(r"\b[A-Z]{2,}\b", label), label
        # A plan says what the command does: a base verb, never a past tense.
        assert not re.match(r"\w+ed\b", label), label
    text = render_plan(
        plan(
            items=[
                {
                    "item": "Lakehouse/Sales",
                    "target": "Sales_LH",
                    "groups": [
                        {"consequence": c, "kind": "table", "names": ["A"]}
                        for c in CONSEQUENCES
                    ],
                }
            ],
            totals=dict.fromkeys(CONSEQUENCES, 1),
        )
    )
    assert not re.search(r"\b[A-Z]{3,}\b", text)
    for word in ("succeeded", "validated", "passed", "certification", "--verbose"):
        assert word not in text
