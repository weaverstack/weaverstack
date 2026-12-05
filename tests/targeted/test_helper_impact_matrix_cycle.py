"""Generated estates: what a changed ``lib/`` helper rebuilds, against an oracle.

Each seed writes a small Lakehouse project. Its helpers import one another in
a random graph, chains, diamonds, shared helpers, cycles and self-imports
included, and every import is spelled one of the ways Python allows: absolute,
from a package, from a module, relative inside ``lib/``, aliased, starred,
inside a function, behind ``try``/``except ImportError`` or ``if
TYPE_CHECKING:``. Each file also mentions a helper it does not import, in a
comment, in a string, and as a top-level module of the same name, none of which
is an import of the helper. Python tables import helpers and depend on one
another; some are Prohibit rebuild. A Python Test imports helpers too. A second
Lakehouse holds helpers and tables of the same names, which nothing changes.

Each scenario picks helpers and tables that changed, and helpers and tables
named in ``rebuild`` and ``no_impact``, and asks for the selection a Build
makes: :func:`weaver.build_bundle.planner.select_items`, with instructions
resolved as a Build resolves them. A change is a Registry signature that no
longer matches the source, which is what an edit looks like to selection.

The oracle computes the expected outcome from the generated edges alone. It
calls nothing in Weaver:

1. A helper root is a helper that changed or that ``rebuild`` names.
2. A table or Test runs a root when an import path from it reaches the root
   through helpers none of which, the root included, ``no_impact`` names.
3. A table is a root when it changed, ``rebuild`` names it, or it runs a root.
4. Impact walks from each root to its readers, along dependencies. It enters a
   table ``no_impact`` names, or a Prohibit rebuild table ``rebuild`` does not
   name, and goes no further. It starts from no table ``no_impact`` names; a
   Prohibit rebuild root changed itself or runs a root, so it starts there.
5. A Prohibit rebuild table impact reaches is kept unless ``rebuild`` names it.
   A ``no_impact`` table impact reaches that is not itself a root is held, and
   so is a table that would run a root only through a ``no_impact`` helper.
6. A root table ``no_impact`` names and ``rebuild`` does not is updated in
   place: neither dropped nor kept, Prohibit rebuild or not.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from factories import FixtureInventory, _write, built_catalogue, item_bindings
from support.weaver_test import weaver_test

from weaver.build_bundle.planner import select_items
from weaver.build_bundle.policy import BuildRequest, resolve
from weaver.catalogue.claims import catalogue_columns
from weaver.catalogue.state import Catalogue
from weaver.catalogue.tables import REGISTRY
from weaver.declaration import parse_item_repository
from weaver.declaration.metadata import ObjectId
from weaver.declaration.model import WeaverDocumentId, WeaverItemId
from weaver.errors import BuildError
from weaver.etl import helper_identity, validation_artefact_id
from weaver.locations import Location

SALES = "Lakehouse/Sales"
STOCK = "Lakehouse/Stock"
TARGETS = {SALES: "Sales_LH", STOCK: "Stock_LH"}
PACKAGES = ((), ("pkg",), ("pkg", "sub"))
SEEDS = range(48)
SCENARIOS = 12


# --- the generated estate -------------------------------------------------------


@dataclass
class Estate:
    """One generated project and the edges it was written from."""

    helpers: dict[str, tuple[str, ...]]  # name -> package beneath lib
    helper_imports: dict[str, set[str]]  # helper -> helpers it imports
    table_imports: dict[str, set[str]]  # table -> helpers it imports
    test_imports: set[str]
    depends: dict[str, set[str]]  # table -> tables it reads
    protected: set[str]
    files: dict[str, str] = field(default_factory=dict)

    def path(self, helper: str) -> str:
        return "/".join(("lib", *self.helpers[helper], helper)) + ".py"

    def module(self, helper: str) -> tuple[str, ...]:
        return ("lib", *self.helpers[helper], helper)


def generate(seed: int) -> Estate:
    rng = random.Random(seed)
    names = [f"h{index}" for index in range(rng.randint(3, 6))]
    helpers = {name: rng.choice(PACKAGES) for name in names}
    helper_imports = {
        name: set(rng.sample(names, rng.choice((0, 1, 1, 2, 2, 3)))) for name in names
    }
    tables = [f"Part{index}" for index in range(rng.randint(4, 7))]
    table_imports = {
        table: set(rng.sample(names, rng.choice((0, 1, 1, 2)))) for table in tables
    }
    depends = {
        table: set(rng.sample(tables[:index], min(index, rng.choice((0, 1, 1, 2)))))
        for index, table in enumerate(tables)
    }
    protected = {table for table in tables if rng.random() < 0.2}
    estate = Estate(
        helpers=helpers,
        helper_imports=helper_imports,
        table_imports=table_imports,
        test_imports=set(rng.sample(names, rng.choice((0, 1, 2)))),
        depends=depends,
        protected=protected,
    )
    for item in (SALES, STOCK):
        estate.files.update(_item_files(estate, item, rng))
    return estate


def _item_files(estate: Estate, item: str, rng: random.Random) -> dict[str, str]:
    files = {f"{item}/schemas/Sales.yml": "Schema ID: Sales\nDescription: Sales.\n"}
    for helper in estate.helpers:
        lines = [
            _import(estate, rng, estate.module(helper), target)
            for target in sorted(estate.helper_imports[helper])
        ]
        lines.append(_decoys(estate, rng, estate.helper_imports[helper]))
        lines.append(f"\n\ndef {helper}_value():\n    return {seed_of(item)}\n")
        files[f"{item}/{estate.path(helper)}"] = "\n".join(lines)
    for table, imports in estate.table_imports.items():
        files[f"{item}/Tables/Sales__{table}.py"] = _table(
            estate, rng, table, imports, protected=table in estate.protected
        )
    files[f"{item}/tests/Sales__Check.py"] = _test(estate, rng, estate.test_imports)
    return files


def seed_of(item: str) -> int:
    return 1 if item == SALES else 2


def _import(estate, rng, current: tuple[str, ...], target: str) -> str:
    """One import of ``target``, written in ``current``, in a random spelling."""

    module = estate.module(target)
    dotted = ".".join(module)
    package, name = ".".join(module[:-1]), module[-1]
    spellings = [
        f"import {dotted}",
        f"import {dotted} as alias_{name}",
        f"from {package} import {name}",
        f"from {package} import {name} as alias_{name}",
        f"from {dotted} import {name}_value",
        f"from {dotted} import *",
        f"def _uses_{name}():\n    import {dotted}\n    return {dotted}",
        (
            f"try:\n    from {dotted} import {name}_value\n"
            f"except ImportError:\n    {name}_value = None"
        ),
        (
            "from typing import TYPE_CHECKING\n"
            f"if TYPE_CHECKING:\n    from {package} import {name}"
        ),
    ]
    if current[:1] == ("lib",):
        # Relative to the importing helper's package.
        here = current[:-1]
        common = 0
        while (
            common < min(len(here), len(module) - 1) and here[common] == module[common]
        ):
            common += 1
        dots = "." * (len(here) - common + 1)
        rest = ".".join(module[common:-1])
        spellings += [
            f"from {dots}{rest} import {name}",
            f"from {dots}{rest + '.' if rest else ''}{name} import {name}_value",
        ]
    return rng.choice(spellings)


def _decoys(estate, rng, imported: set[str]) -> str:
    """Mentions of a helper that import nothing from ``lib/``."""

    others = sorted(set(estate.helpers) - imported)
    if not others:
        return ""
    other = rng.choice(others)
    dotted = ".".join(estate.module(other))
    return (
        f"# import {dotted}\n"
        f'NOTE = "from {dotted} import {other}_value"\n'
        f"import {other}\n"
    )


def _table(estate, rng, table, imports, *, protected) -> str:
    listed = "".join(f"  - Sales.{dep}\n" for dep in sorted(estate.depends[table]))
    dependencies = f"Dependencies:\n{listed}" if listed else "Dependencies: []\n"
    guard = "Prohibit rebuild: true\n" if protected else ""
    lines = [
        _import(estate, rng, ("Tables", f"Sales__{table}"), helper)
        for helper in sorted(imports)
    ]
    return f'''"""
Table ID: Sales.{table}
Description: A table.
Lineage: A source system.
Primary key: Id
{dependencies}{guard}Schema:
  Id: string
"""
{chr(10).join(lines)}
{_decoys(estate, rng, imports)}
from weaver import Table

class Sales__{table}(Table):
    def read(self):
        return [], []
'''


def _test(estate, rng, imports) -> str:
    lines = [
        _import(estate, rng, ("tests", "Sales__Check"), helper)
        for helper in sorted(imports)
    ]
    return f'''"""
Test ID: Sales.Check
Description: A declared test.
Primary key: Id
"""
{chr(10).join(lines)}
from weaver import Test

class Sales__Check(Test):
    def expected(self):
        return None

    def actual(self):
        return None
'''


# --- the oracle ---------------------------------------------------------------------


@dataclass(frozen=True)
class Scenario:
    changed_helpers: frozenset[str]
    changed_tables: frozenset[str]
    rebuild_helpers: frozenset[str]
    rebuild_tables: frozenset[str]
    cut_helpers: frozenset[str]
    cut_tables: frozenset[str]


@dataclass
class Expected:
    rebuilt_tables: set[str]
    kept: set[str]
    in_place: set[str]
    held: set[str]
    helpers: set[str]
    test: bool
    imported: set[str]


def scenarios(estate: Estate, seed: int):
    rng = random.Random(seed * 7919 + 1)
    helpers, tables = sorted(estate.helpers), sorted(estate.table_imports)

    def some(values, weights=(0, 1, 1, 2)):
        return frozenset(rng.sample(values, min(len(values), rng.choice(weights))))

    for _ in range(SCENARIOS):
        rebuild_tables = some(tables, (0, 0, 0, 1))
        yield Scenario(
            changed_helpers=some(helpers, (1, 1, 2)),
            changed_tables=some(tables, (0, 0, 1)),
            rebuild_helpers=some(helpers, (0, 0, 0, 1)),
            rebuild_tables=rebuild_tables,
            cut_helpers=some(helpers, (0, 0, 1, 2)),
            cut_tables=some(sorted(set(tables) - rebuild_tables), (0, 0, 1)),
        )


def runs_root(estate, start: set[str], roots: set[str], cut: set[str]) -> bool:
    """Whether a file importing ``start`` reaches a root through uncut helpers."""

    pending = [helper for helper in start if helper not in cut]
    seen = set()
    while pending:
        helper = pending.pop()
        if helper in seen:
            continue
        seen.add(helper)
        if helper in roots:
            return True
        pending.extend(
            target for target in estate.helper_imports[helper] if target not in cut
        )
    return False


def oracle(estate: Estate, scenario: Scenario) -> Expected:
    helper_roots = set(scenario.changed_helpers | scenario.rebuild_helpers)
    cut_helpers = set(scenario.cut_helpers)
    cut_tables = set(scenario.cut_tables)
    running = {
        table
        for table, imports in estate.table_imports.items()
        if runs_root(estate, imports, helper_roots, cut_helpers)
    }
    roots = set(scenario.changed_tables | scenario.rebuild_tables) | running
    guarded = set(estate.protected) - set(scenario.rebuild_tables)
    stops = cut_tables | guarded
    readers = {table: set() for table in estate.depends}
    for table, deps in estate.depends.items():
        for dep in deps:
            readers[dep].add(table)
    impacted, held = set(roots), set()
    for root in roots:
        if root in cut_tables:
            continue
        pending, seen = list(readers[root]), set()
        while pending:
            table = pending.pop()
            if table in seen:
                continue
            seen.add(table)
            if table in cut_tables and table not in roots:
                held.add(table)
                continue
            impacted.add(table)
            if table not in stops:
                pending.extend(readers[table])
    cut_off = {
        table
        for table, imports in estate.table_imports.items()
        if table not in running and runs_root(estate, imports, helper_roots, set())
    }
    held = (held | cut_off) - impacted
    in_place = (roots & cut_tables) - set(scenario.rebuild_tables)
    kept = (impacted & guarded) - in_place
    return Expected(
        rebuilt_tables=impacted - kept - in_place,
        kept=kept,
        in_place=in_place,
        held=held,
        helpers=helper_roots,
        test=runs_root(estate, estate.test_imports, helper_roots, cut_helpers),
        imported=running - set(scenario.changed_tables | scenario.rebuild_tables),
    )


# --- asking the Build ------------------------------------------------------------


def table_id(table: str, item: str = SALES) -> WeaverDocumentId:
    return WeaverDocumentId.parse(f"{item}/Tables/Sales.{table}")


def helper_id(estate: Estate, helper: str, item: str = SALES) -> WeaverDocumentId:
    return helper_identity(WeaverItemId.parse(item), estate.path(helper))


TEST_MODULE = validation_artefact_id(
    WeaverItemId.parse(SALES), "Test", ObjectId("Sales", "Check")
)


def parsed(estate: Estate, root: Path):
    for relative, text in estate.files.items():
        _write(root, relative, text)
    repository = parse_item_repository(Location(str(root)))
    bindings = item_bindings(*TARGETS.items())
    inventories = {
        binding.item: FixtureInventory.from_repository(
            repository,
            item=binding.item,
            target_id=binding.to_bound_target().id,
            target_name=TARGETS[str(binding.item)],
        )
        for binding in bindings.entries
    }
    return repository, built_catalogue(repository, bindings), inventories


def edited(catalogue: Catalogue, identities) -> Catalogue:
    """The catalogue as it reads once these objects' sources have changed."""

    stale = {
        (str(identity.item), *catalogue_columns(identity)) for identity in identities
    }
    rows = {}
    for item, tables in catalogue.rows.items():
        rows[item] = dict(tables)
        rows[item][REGISTRY.name] = tuple(
            {**row, "signature": "0" * 64}
            if (str(item), row["schema_name"], row["object_name"]) in stale
            else row
            for row in tables.get(REGISTRY.name, ())
        )
    return Catalogue(rows=rows, materialised=catalogue.materialised)


def escaped(text: str) -> str:
    return text.replace(".", r"\.")


def request(estate: Estate, scenario: Scenario) -> BuildRequest:
    """Helpers named with their item, since the other item has the same paths."""

    def helper(name):
        return escaped(f"{SALES}/{estate.path(name)}")

    def table(name):
        return escaped(f"{SALES}/Tables/Sales.{name}")

    return BuildRequest.of(
        rebuild=[helper(h) for h in sorted(scenario.rebuild_helpers)]
        + [table(t) for t in sorted(scenario.rebuild_tables)],
        no_impact=[helper(h) for h in sorted(scenario.cut_helpers)]
        + [table(t) for t in sorted(scenario.cut_tables)],
    )


def select(repository, catalogue, inventories, estate, scenario):
    by_item = {WeaverItemId.parse(item): item for item in TARGETS}
    directives = resolve(
        request(estate, scenario), repository=repository, by_item=by_item
    )
    return select_items(
        repository,
        edited(
            catalogue,
            [helper_id(estate, h) for h in scenario.changed_helpers]
            + [table_id(t) for t in scenario.changed_tables],
        ),
        by_item=by_item,
        inventories=inventories,
        directives=directives,
    )


# --- the matrix ------------------------------------------------------------------------


@pytest.fixture(scope="module")
def estates(tmp_path_factory):
    cache = {}

    def get(seed):
        if seed not in cache:
            estate = generate(seed)
            root = tmp_path_factory.mktemp(f"seed{seed}")
            cache[seed] = (estate, *parsed(estate, root))
        return cache[seed]

    return get


@weaver_test()
@pytest.mark.parametrize("seed", SEEDS)
def test_selection_matches_the_oracle(estates, seed):
    estate, repository, catalogue, inventories = estates(seed)
    for scenario in scenarios(estate, seed):
        expected = oracle(estate, scenario)
        selection = select(repository, catalogue, inventories, estate, scenario)
        context = (seed, scenario, estate)

        dropped = set(selection.selected_for_drop)
        assert dropped == (
            {table_id(t) for t in expected.rebuilt_tables}
            | {helper_id(estate, h) for h in expected.helpers}
            | ({TEST_MODULE} if expected.test else set())
        ), context
        assert set(selection.prohibited) == {table_id(t) for t in expected.kept}, (
            context
        )
        assert set(selection.in_place) == {table_id(t) for t in expected.in_place}, (
            context
        )
        assert set(selection.impact.held) == {table_id(t) for t in expected.held}, (
            context
        )
        # The other item's helpers and tables share every path and name.
        assert not any(
            str(identity.item) == STOCK
            for identity in dropped | set(selection.impact.held)
        ), context

        imported = {table_id(t) for t in expected.imported}
        assert set(selection.impact.imported) == imported | (
            {TEST_MODULE} if expected.test else set()
        ), context
        for identity in selection.impact.imported:
            cause = selection.cause(identity)
            assert cause.startswith("imports lib/"), (context, identity, cause)
            origin = selection.impact.origins[identity]
            assert origin in {helper_id(estate, h) for h in expected.helpers}
            through = selection.impact.through.get(identity)
            if through is not None and identity != TEST_MODULE:
                table = identity.object_id.object
                assert through in {
                    helper_id(estate, h) for h in estate.table_imports[table]
                }, context
        for identity in set(selection.impact.held):
            assert "--no-impact" in selection.cause(identity), context

        again = select(repository, catalogue, inventories, estate, scenario)
        assert again.to_mapping() == selection.to_mapping(), context
        assert again.impact.origins == selection.impact.origins, context


@weaver_test()
@pytest.mark.parametrize("seed", SEEDS[:12])
def test_an_unchanged_estate_selects_nothing(estates, seed):
    estate, repository, catalogue, inventories = estates(seed)
    selection = select(
        repository,
        catalogue,
        inventories,
        estate,
        Scenario(*(frozenset(),) * 6),
    )
    assert selection.selected_for_drop == () and selection.selected_for_build == ()


@weaver_test()
def test_a_helper_path_two_items_share_is_refused_without_its_item(estates):
    estate, repository, catalogue, inventories = estates(0)
    helper = next(iter(estate.helpers))
    by_item = {WeaverItemId.parse(item): item for item in TARGETS}
    with pytest.raises(BuildError, match="names more than one object"):
        resolve(
            BuildRequest.of(no_impact=[escaped(estate.path(helper))]),
            repository=repository,
            by_item=by_item,
        )
    one = resolve(
        BuildRequest.of(no_impact=[escaped(estate.path(helper))]),
        repository=repository,
        by_item={WeaverItemId.parse(SALES): SALES},
    )
    assert one.no_impact == {helper_id(estate, helper)}
    both = resolve(
        BuildRequest.of(no_impact=[".*/" + escaped(estate.path(helper))]),
        repository=repository,
        by_item=by_item,
    )
    assert both.no_impact == {
        helper_id(estate, helper, SALES),
        helper_id(estate, helper, STOCK),
    }
