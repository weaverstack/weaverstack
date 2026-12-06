"""Every spelling of every object, and patterns over them, in an estate of collisions.

Build's ``--rebuild``/``--no-impact`` and Load's ``--name`` share one rule: a
full name names one object, a shorter spelling names an object only when no
other object answers to it, and a pattern may reach many objects only through
their full names. The named-case matrices show what a Build then does; these
tests go through every spelling instead of chosen ones, through both callers,
and hold each answer to the rule.

The estate collides on purpose. ``Sales.Order`` is a table and a Folder in the
Lakehouse Sales, a table in the Lakehouse Archive, a table in the Warehouse
Reporting and a table in a Lakehouse named ``Tables``. A Warehouse shares the
name Sales with a Lakehouse and a table name with it, and a Folder in one item
shares its ``Schema.Object`` with a Warehouse table in another.
"""

from __future__ import annotations

import itertools
import re

import pytest
from support.weaver_test import weaver_test
from test_joined_run_representation import EVERYTHING, central, items, plan, state
from test_joined_run_representation import team as team_catalogue
from test_load_dag_representation import (
    _catalogue,
    _delta_table,
    _folder,
    _installation,
    _rows,
    _warehouse_table,
)

from weaver.build_bundle.directives import match, object_key
from weaver.declaration.model import WeaverDocumentId, WeaverItemId
from weaver.errors import BuildError, LoadError
from weaver.load_plan import load_dag

ESTATE = {
    ("Lakehouse/Sales", "Sales_LH"): (
        ("table", "Sales", "Order"),
        ("folder", "Sales", "Order"),
        ("table", "Sales", "Line"),
        ("folder", "Sales", "Drop"),
    ),
    ("Lakehouse/Archive", "Archive_LH"): (
        ("table", "Sales", "Order"),
        ("folder", "Ops", "Log"),
    ),
    ("Lakehouse/Tables", "Tables_LH"): (("table", "Sales", "Order"),),
    ("Warehouse/Reporting", "Reporting_WH"): (
        ("table", "Sales", "Order"),
        ("table", "Sales", "Summary"),
        ("table", "Ops", "Log"),
    ),
    ("Warehouse/Sales", "Sales_WH"): (
        ("table", "Sales", "Line"),
        ("table", "Finance", "Budget"),
    ),
}


def _identity(item: str, kind: str, schema: str, name: str) -> WeaverDocumentId:
    area = "Files/" if kind == "folder" else "Tables/"
    spelled = f"{schema}.{name}"
    if item.startswith("Lakehouse/"):
        spelled = area + spelled
    return WeaverDocumentId.parse(f"{item}/{spelled}")


OBJECTS = tuple(
    _identity(item, kind, schema, name)
    for (item, _), declared in ESTATE.items()
    for kind, schema, name in declared
)
ITEMS = tuple(WeaverItemId.parse(item) for item, _ in ESTATE)


def _rows_for(item: str, kind: str, schema: str, name: str):
    if item.startswith("Warehouse/"):
        return _warehouse_table(item, schema, name)
    if kind == "folder":
        return _folder(item, schema, name)
    return _delta_table(item, schema, name)


INSTALLED = _catalogue(
    **{
        item: _rows(
            Installation=[_installation(item, target)],
            Registry=[
                row
                for kind, schema, name in declared
                for row in _rows_for(item, kind, schema, name)
            ],
        )
        for (item, target), declared in ESTATE.items()
    }
).dag()


def full(identity) -> str:
    return str(identity)


def shorter(identity) -> tuple[str, str]:
    return object_key(identity), identity.object_id.qualified


def answering(spelling: str) -> set[str]:
    """Every object answering to one shorter spelling, ignoring case."""

    folded = spelling.casefold()
    return {
        full(identity)
        for identity in OBJECTS
        if folded in {written.casefold() for written in shorter(identity)}
    }


# --- the two callers, reduced to one answer ------------------------------------


def build_answer(pattern: str):
    """``("chose", names)``, ``("ambiguous", suggestions)`` or ``("none", ())``."""

    try:
        return "chose", frozenset(
            map(str, match(pattern, OBJECTS, described="--rebuild"))
        )
    except BuildError as error:
        return _refusal(str(error))


def load_answer(pattern: str):
    try:
        dag = load_dag(INSTALLED, items=ITEMS, names=(pattern,))
    except LoadError as error:
        return _refusal(str(error))
    return "chose", frozenset(
        str(node.logical_id) for node in dag.nodes if node.logical_id is not None
    )


def _refusal(message: str):
    listed = re.search(r"names more than one [\w ]*object: (.*)\. Choose one", message)
    if listed:
        return "ambiguous", tuple(listed.group(1).split(", "))
    assert "matches" in message, message
    return "none", ()


def answers(pattern: str):
    """Build's answer, after proving Load gives the same one."""

    built = build_answer(pattern)
    assert load_answer(pattern) == built, pattern
    return built


def suggested_objects(suggestions) -> set[str]:
    """What each suggested name selects, proving it selects exactly one object."""

    found = set()
    for name in suggestions:
        outcome, chosen = answers(name)
        assert outcome == "chose" and len(chosen) == 1, (name, outcome, chosen)
        found |= chosen
    assert len(found) == len(suggestions)
    return found


# --- every literal spelling ------------------------------------------------------


def _cased(spelling: str):
    return dict.fromkeys((spelling, spelling.lower(), spelling.upper()))


LITERALS = sorted(
    {
        (written, typed)
        for identity in OBJECTS
        for spelling in (full(identity), *shorter(identity))
        for written in _cased(spelling)
        for typed in (written, re.escape(written))
    }
)


@weaver_test()
@pytest.mark.parametrize(("written", "typed"), LITERALS)
def test_every_spelling_names_one_object_or_is_refused_with_names_that_do(
    written, typed
):
    """As typed, and escaped: an unescaped dot matches any character."""

    outcome, result = answers(typed)

    by_full = {
        full(identity)
        for identity in OBJECTS
        if full(identity).casefold() == written.casefold()
    }
    if by_full:
        assert (outcome, result) == ("chose", frozenset(by_full))
        return
    named = answering(written)
    assert named, written
    if len(named) == 1:
        assert (outcome, result) == ("chose", frozenset(named))
    else:
        assert outcome == "ambiguous"
        assert suggested_objects(result) == named


@weaver_test()
def test_the_estate_holds_the_collisions_it_claims():
    """Guards the fixture: without collisions the tests above prove little."""

    assert len(answering("Sales.Order")) == 5
    assert answering("Tables/Sales.Order") == {
        "Lakehouse/Archive/Tables/Sales.Order",
        "Lakehouse/Sales/Tables/Sales.Order",
        "Lakehouse/Tables/Tables/Sales.Order",
    }
    assert answering("Ops.Log") == {
        "Lakehouse/Archive/Files/Ops.Log",
        "Warehouse/Reporting/Ops.Log",
    }
    assert answering("Sales.Line") == {
        "Lakehouse/Sales/Tables/Sales.Line",
        "Warehouse/Sales/Sales.Line",
    }
    assert answering("Finance.Budget") == {"Warehouse/Sales/Finance.Budget"}
    assert answering("Files/Sales.Order") == {"Lakehouse/Sales/Files/Sales.Order"}


# --- patterns ------------------------------------------------------------------------


def _spellings() -> list[str]:
    return sorted(
        {
            spelling
            for identity in OBJECTS
            for spelling in (full(identity), *shorter(identity))
        }
    )


def _patterns() -> list[str]:
    spellings = [re.escape(spelling) for spelling in _spellings()]
    bares = sorted({re.escape(identity.object_id.qualified) for identity in OBJECTS})
    found = {f"{one}|{other}" for one, other in itertools.combinations(spellings, 2)}
    for bare in bares:
        found |= {
            f"(Tables/)?{bare}",
            f"(Files/)?{bare}",
            f"((Tables|Files)/)?{bare}",
            f".*{bare}",
            f".*/{bare}",
            f"\\w+/{bare}",
            f"Lakehouse/\\w+/Tables/{bare}",
            f"(Lakehouse|Warehouse)/Sales/(Tables/)?{bare}",
        }
    for schema in ("Sales", "Ops", "Finance"):
        found |= {f"{schema}\\..*", f"Tables/{schema}\\..*", f".*/{schema}\\.\\w+"}
    found |= {".*", "Lakehouse/.*", "Warehouse/.*", "Tables/.*", "Files/.*"}
    return sorted(found)


PATTERNS = _patterns()


@weaver_test()
def test_every_pattern_reaches_only_what_it_names_or_is_refused():
    """For each pattern, Build and Load agree, and the answer keeps the rule.

    A pattern selects exactly the objects it matches by some spelling. It is
    refused exactly when a shorter spelling it matches is answered by several
    objects whose full names it does not all match, and then the refusal names
    precisely those objects.
    """

    assert len(PATTERNS) > 300
    checked = {"chose": 0, "ambiguous": 0, "none": 0}
    for text in PATTERNS:
        pattern = re.compile(text, re.IGNORECASE)
        outcome, result = answers(text)
        checked[outcome] += 1

        by_full = {
            full(identity) for identity in OBJECTS if pattern.fullmatch(full(identity))
        }
        reached = {
            full(identity)
            for identity in OBJECTS
            if any(pattern.fullmatch(spelling) for spelling in shorter(identity))
        }
        unclear = set()
        for spelling in {s for identity in OBJECTS for s in shorter(identity)}:
            if pattern.fullmatch(spelling):
                named = answering(spelling)
                if len(named) > 1 and not named <= by_full:
                    unclear |= named

        if unclear:
            assert outcome == "ambiguous", text
            assert suggested_objects(result) == unclear, text
        elif by_full | reached:
            assert (outcome, result) == ("chose", frozenset(by_full | reached)), text
        else:
            assert outcome == "none", text

    assert all(checked.values()), checked


@weaver_test()
@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        (r"(Tables/)?Sales\.Line", "ambiguous"),
        (r"(Files/)?Ops\.Log", "ambiguous"),
        (r"Sales\.Line|Warehouse/Sales/Sales\.Line", "ambiguous"),
        (r"Lakehouse/Archive/Files/Ops\.Log|Ops\.Log", "ambiguous"),
        (r".*/Sales\.Line", "chose"),
        (r"Lakehouse/Sales/Tables/Sales\.Line|Warehouse/Sales/Sales\.Line", "chose"),
    ],
)
def test_a_pattern_cannot_reach_a_shared_name_by_another_spelling(pattern, expected):
    """``Sales.Line`` names a Lakehouse table and a Warehouse table.

    Each object used to be judged by the first of its spellings the pattern
    matched, so the Lakehouse table answered as ``Tables/Sales.Line``, the
    Warehouse table alone as ``Sales.Line``, and the pattern reached both.
    """

    assert answers(pattern)[0] == expected


# --- several catalogues in one load -----------------------------------------------


def _joined_load(name: str):
    held = state(
        ("Central", central()),
        ("Sales", team_catalogue()),
        ("Finance", team_catalogue()),
    )
    chosen = items(*EVERYTHING, ("Finance", ("Lakehouse/Bridge", "Warehouse/Mart")))
    graph = plan(held, chosen, names=(name,))
    return sorted(
        (node.owner, str(node.logical_id))
        for node in graph.nodes
        if node.logical_id is not None
    )


@weaver_test()
@pytest.mark.parametrize(
    "name",
    ["MART.Summary", "Warehouse/Mart/MART.Summary", r"Warehouse/Mart/MART\.\w+"],
)
def test_a_name_two_catalogues_install_is_refused_and_names_each_by_its_catalogue(
    name,
):
    with pytest.raises(LoadError) as raised:
        _joined_load(name)

    assert (
        "Finance::Warehouse/Mart/MART.Summary, Sales::Warehouse/Mart/MART.Summary. "
        "Choose one of these names"
    ) in str(raised.value)


@weaver_test()
@pytest.mark.parametrize(
    ("name", "expected"),
    [
        (
            "Sales::Warehouse/Mart/MART.Summary",
            [("Sales", "Warehouse/Mart/MART.Summary")],
        ),
        (
            "finance::warehouse/mart/mart.summary",
            [("Finance", "Warehouse/Mart/MART.Summary")],
        ),
        (
            r".*::Warehouse/Mart/MART\.Summary",
            [
                ("Finance", "Warehouse/Mart/MART.Summary"),
                ("Sales", "Warehouse/Mart/MART.Summary"),
            ],
        ),
        ("GOLD.CustomerSales", [("Central", "Warehouse/Gold/GOLD.CustomerSales")]),
        (
            "Warehouse/Gold/GOLD.CustomerSales",
            [("Central", "Warehouse/Gold/GOLD.CustomerSales")],
        ),
    ],
)
def test_a_name_in_one_catalogue_or_a_labelled_name_selects_exactly_that(
    name, expected
):
    assert _joined_load(name) == expected
