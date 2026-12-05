"""Builds in sequence after a ``lib/`` helper changes.

A Python document signs its own file, and a helper its own bytes. A changed
helper still changes what its importers run, so every installed object that
imports it, directly or through other helpers, is rebuilt as though its own
file had changed, and impact carries on to what reads them. ``no_impact``
naming the helper sets aside its own change: it is deployed with its build
date kept, and none of its importers is impacted. Naming a helper that did not
change sets nothing aside.

The estate: in the Lakehouse Sales, ``lib/dates.py``; ``lib/fiscal.py``,
which imports it; ``lib/text.py``; and ``lib/pkg/codes.py``, which imports
``text`` relatively. Python tables import them in several spellings, and one
mentions ``lib.dates`` only in a comment and a string. ``Sales.Vault`` is
Prohibit rebuild. A Python Test imports ``fiscal``. The Warehouse Reporting
reads ``Sales.Orders`` and ``Sales.Names`` through pointers. The Lakehouse
Stock has its own ``lib/dates.py`` at the same path.

Every case drives the public ``weaver.build`` through the real planner and
executor (:mod:`support.build_lifecycle`) and asserts what the estate holds
afterwards: which tables lost their data, whose Registry row, LoadStatus,
Bookmark and TestStatus were reset, what the dry run said and why, and that
the next ordinary Build plans nothing. Expectations are written by hand.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass

import pytest
from support.build_lifecycle import Lifecycle, is_sentinel
from support.weaver_test import weaver_test

SALES = "Lakehouse/Sales"
STOCK = "Lakehouse/Stock"
REPORTING = "Warehouse/Reporting"
TARGETS = {SALES: "Sales_LH", STOCK: "Stock_LH", REPORTING: "Reporting_WH"}


# --- the estate ------------------------------------------------------------------

DATES = "def parse(value):\n    return value\n"
FISCAL = "from lib.dates import parse\n\n\ndef year(value):\n    return parse(value)\n"
TEXT = "def clean(value):\n    return value.strip()\n"
CODES = "from .. import text\n\n\ndef code(value):\n    return text.clean(value)\n"

HELPERS = {
    f"{SALES}/lib/dates.py": DATES,
    f"{SALES}/lib/fiscal.py": FISCAL,
    f"{SALES}/lib/text.py": TEXT,
    f"{SALES}/lib/pkg/codes.py": CODES,
    f"{STOCK}/lib/dates.py": DATES,
}


def python_table(object_id, imports="", deps=(), *, protected=False, note=""):
    listed = "".join(f"  - {dep}\n" for dep in deps)
    dependencies = f"Dependencies:\n{listed}" if deps else "Dependencies: []\n"
    guard = "Prohibit rebuild: true\n" if protected else ""
    name = object_id.replace(".", "__")
    return f'''"""
Table ID: {object_id}
Description: A table.
Lineage: A source system.
Primary key: Id
{dependencies}{guard}Schema:
  Id: string
"""
{imports}
from weaver import Table

class {name}(Table):
    def read(self):
        return [], []
{note}'''


CHECK = '''"""
Test ID: Sales.Check
Description: Every ledger row has a year.
Primary key: Id
"""
from lib.fiscal import year
from weaver import Test

class Sales__Check(Test):
    def expected(self):
        return None

    def actual(self):
        return None
'''

NAMES_IMPORTS = (
    "from lib import text\n"
    "try:\n    from lib.speed import fast\nexcept ImportError:\n    fast = None\n"
)

WSUM = """/*
Table ID: Sales.WSum

Description: A table.

Lineage: $Sales.Portable

Primary key: Id

Dependencies:
  - Sales.Portable
*/
select Id from Sales.Portable
"""

WMIX = """/*
View ID: Sales.WMix

Description: A view.

Lineage: Orders and names, through two pointers.

Dependencies:
  - Sales.Portable
  - Sales.Other
*/
select Id from Sales.Portable union all select Id from Sales.Other
"""

POINTERS = (
    "logical:\n"
    f"  {REPORTING}/Sales.Portable: {SALES}/Tables/Sales.Orders\n"
    f"  {REPORTING}/Sales.Other: {SALES}/Tables/Sales.Names\n"
)


@dataclass(frozen=True)
class Node:
    """One authored object: where it lives and how its file is written."""

    identity: str
    target: str
    area: str
    name: str
    path: str | None
    text: str | None
    data: bool = True


def _sales(short, imports="", deps=(), **flags) -> Node:
    name = f"Sales.{short}"
    return Node(
        f"{SALES}/Tables/{name}",
        TARGETS[SALES],
        "tables",
        name,
        f"{SALES}/Tables/Sales__{short}.py",
        python_table(name, imports, deps, **flags),
    )


NODES = {
    "Orders": _sales("Orders", "from lib.dates import parse"),
    "Daily": _sales("Daily", deps=["Sales.Orders"]),
    "Ledger": _sales("Ledger", "import lib.fiscal as fiscal"),
    "Close": _sales("Close", deps=["Sales.Ledger"]),
    "Names": _sales("Names", NAMES_IMPORTS),
    "Codes": _sales("Codes", "from lib.pkg.codes import code"),
    "Both": _sales(
        "Both",
        "from lib.dates import parse\n\n\n"
        "def _late():\n    import lib.text\n    return lib.text\n",
    ),
    "Plain": _sales(
        "Plain",
        "# from lib.dates import parse\n"
        "NOTE = 'import lib.dates'\n"
        "import dates  # a top-level module, not lib/dates.py\n",
    ),
    "Vault": _sales("Vault", "from lib.dates import parse", protected=True),
    "Audit": _sales("Audit", deps=["Sales.Vault"]),
    "Items": Node(
        f"{STOCK}/Tables/Stock.Items",
        TARGETS[STOCK],
        "tables",
        "Stock.Items",
        f"{STOCK}/Tables/Stock__Items.py",
        python_table("Stock.Items", "from lib.dates import parse"),
    ),
    "Portable": Node(
        f"{REPORTING}/Sales.Portable",
        TARGETS[REPORTING],
        "views",
        "Sales.Portable",
        None,
        None,
        data=False,
    ),
    "Other": Node(
        f"{REPORTING}/Sales.Other",
        TARGETS[REPORTING],
        "views",
        "Sales.Other",
        None,
        None,
        data=False,
    ),
    "WSum": Node(
        f"{REPORTING}/Sales.WSum",
        TARGETS[REPORTING],
        "tables",
        "Sales.WSum",
        f"{REPORTING}/Sales.WSum.sql",
        WSUM,
    ),
    "WMix": Node(
        f"{REPORTING}/Sales.WMix",
        TARGETS[REPORTING],
        "views",
        "Sales.WMix",
        f"{REPORTING}/Sales.WMix.sql",
        WMIX,
        data=False,
    ),
}

#: What a ``lib/dates.py`` change reaches, by hand: Orders, Both and Vault
#: import it; Ledger imports fiscal, which imports it. Daily, Close and Audit
#: read Orders, Ledger and Vault; Reporting reads Orders through Portable.
#: Vault, Prohibit rebuild, is kept, and impact goes on through it.
DATES_REACH = ("Orders", "Daily", "Ledger", "Close", "Both", "Audit", "WSum", "WMix")
DATES_KEPT = ("Vault",)


def project() -> dict[str, str]:
    files = {
        f"{SALES}/schemas/Sales.yml": "Schema ID: Sales\nDescription: Sales.\n",
        f"{STOCK}/schemas/Stock.yml": "Schema ID: Stock\nDescription: Stock.\n",
        f"{REPORTING}/schemas/Sales.yml": "Schema ID: Sales\nDescription: Sales.\n",
        f"{REPORTING}/shortcuts.yml": POINTERS,
        f"{SALES}/tests/Sales__Check.py": CHECK,
        **HELPERS,
    }
    for node in NODES.values():
        if node.path is not None:
            files[node.path] = node.text
    return files


@pytest.fixture(scope="module")
def settled(tmp_path_factory):
    """The estate after one Build of everything, one load and one test run."""

    monkeypatch = pytest.MonkeyPatch()
    try:
        life = Lifecycle(
            tmp_path_factory.mktemp("settled") / "repo",
            project(),
            monkeypatch,
            targets=TARGETS,
        )
        first = life.build()
        assert first.error is None and first.result.succeeded, first.error
        life.load()
        life.tested(SALES, "Sales", "Check")
        return copy.deepcopy((life.rows, life.physical, life.contents))
    finally:
        monkeypatch.undo()


@pytest.fixture
def life(settled, tmp_path, monkeypatch):
    estate = Lifecycle(tmp_path / "repo", project(), monkeypatch, targets=TARGETS)
    estate.rows, estate.physical, estate.contents = copy.deepcopy(settled)
    return estate


def edit(life, relative: str, text: str | None) -> None:
    life.edit(relative, text)


def edit_node(life, short: str, note: str = "# revised\n") -> None:
    node = NODES[short]
    life.edit(node.path, node.text + note)


# --- what each case asserts -------------------------------------------------------


def snapshot(life) -> dict:
    return {
        short: (
            copy.deepcopy(life.registered(node.identity)),
            life.status(node.identity),
            life.content(node.target, node.area, node.name),
        )
        for short, node in NODES.items()
    }


def check_status(life) -> str | None:
    return life.test_status(SALES, "Sales", "Check")


def assert_outcome(
    life,
    before,
    step,
    *,
    rebuilt=(),
    refreshed=(),
    copied=(),
    kept=(),
    in_place=(),
    dated=None,
):
    """Every authored object's outcome, read off the estate the Build left.

    ``rebuilt`` lose their data and are certified again with LoadStatus Pending
    and the bookmark reset; ``refreshed`` pointers hold no data; ``copied``
    are borrowed objects materialised from their source; ``kept`` keep their
    data and Bookmark and go Pending; ``in_place`` keep their data, run state
    and build date. The build date moves for ``dated``, by default every
    rebuilt, refreshed, copied and kept object. Everything else keeps its
    data, Registry row and run state exactly.
    """

    assert step.error is None, step.error
    assert step.result.succeeded, step.statuses
    dated = {*rebuilt, *refreshed, *copied, *kept} if dated is None else set(dated)
    for short, node in NODES.items():
        registry, status, content = before[short]
        row = life.registered(node.identity)
        assert row is not None, f"{short} is no longer certified"
        moved = row["build_datetime"] != registry["build_datetime"]
        assert moved == (short in dated), (short, moved)
        found = life.content(node.target, node.area, node.name)
        if short in (*rebuilt, *refreshed, *copied):
            if node.data:
                expected = "copied" if short in copied else "empty"
                assert found == expected, short
                result, bookmark = life.status(node.identity)
                assert result == "pending", short
                assert is_sentinel(bookmark), short
        elif short in kept:
            assert found == content, short
            assert life.status(node.identity) == ("pending", status[1]), short
        else:
            if short not in in_place:
                assert row == registry, f"{short} was re-certified"
            assert life.status(node.identity) == status, short
            assert found == content, short


def helper_row(life, path: str, item: str = SALES) -> dict:
    """A helper's Registry row."""

    from weaver.declaration.model import WeaverItemId

    item_type, item_name = item.split("/")
    (row,) = [
        row
        for row in life.rows[WeaverItemId(item_type, item_name)]["Registry"]
        if f"{row.get('schema_name')}/{row.get('object_name')}" == f"_/Load/{path}"
    ]
    return copy.deepcopy(row)


def assert_settled(life):
    """The next ordinary Build plans nothing at all."""

    step = life.build(dry_run=True)
    assert step.error is None, step.error
    assert step.selection.selected_for_build == (), step.selection.selected_for_build
    assert step.selection.selected_for_drop == ()
    return step


def reasons(step) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for effect in step.result.preview.effects:
        text = " ".join(filter(None, (effect.reason, effect.detail)))
        found.setdefault(effect.name, []).append(text)
    return found


def assert_reasons(step, expected: dict[str, str]) -> None:
    """Each named object's dry-run line carries exactly this reason."""

    assert step.error is None, step.error
    found = {
        effect.name: effect.reason
        for effect in step.result.preview.effects
        if effect.reason is not None
    }
    for short, reason in expected.items():
        assert found.get(NODES[short].name) == reason, (short, found)


def helper_deployed(step, path: str, item: str = SALES) -> bool:
    slug = f"runtime-{item}/file-_/Load/{path}".replace("/", "--")
    return slug in step.calls


# --- a helper edit ---------------------------------------------------------------


@weaver_test()
@pytest.mark.parametrize(
    "revised",
    [
        DATES.replace("return value", "return value.strip()"),
        DATES + "# A comment changes the bytes, so the helper changed.\n",
        DATES + "\n\n",
    ],
    ids=["code", "comment-only", "whitespace-only"],
)
def test_a_helper_edit_rebuilds_its_importers_and_their_readers(life, revised):
    edit(life, f"{SALES}/lib/dates.py", revised)

    preview = life.build(dry_run=True)
    assert_reasons(
        preview,
        {
            "Orders": "imports lib/dates.py, which changed",
            "Both": "imports lib/dates.py, which changed",
            "Ledger": "imports lib/dates.py, which changed, through lib/fiscal.py",
            "Vault": "imports lib/dates.py, which changed",
            "Daily": "impact from Sales.Orders",
            "Close": "impact from Sales.Ledger",
            "Audit": "impact from Sales.Vault",
        },
    )
    assert "Prohibit rebuild" in " ".join(reasons(preview)["Sales.Vault"])

    before = snapshot(life)
    step = life.build()
    assert_outcome(
        life,
        before,
        step,
        rebuilt=DATES_REACH,
        refreshed=("Portable",),
        kept=DATES_KEPT,
    )
    assert helper_deployed(step, "lib/dates.py")
    assert not helper_deployed(step, "lib/dates.py", STOCK)
    assert check_status(life) == "pending"
    assert_settled(life)


@weaver_test()
def test_a_helper_imported_only_through_another_rebuilds_that_ones_importers(life):
    edit(life, f"{SALES}/lib/fiscal.py", FISCAL + "# revised\n")
    before = snapshot(life)
    step = life.build()
    assert_outcome(life, before, step, rebuilt=("Ledger", "Close"))
    assert check_status(life) == "pending"
    assert_settled(life)


@weaver_test()
def test_of_two_helpers_only_the_changed_ones_importers_rebuild(life):
    """``codes`` imports ``text`` relatively; Both imports it inside a function."""

    edit(life, f"{SALES}/lib/text.py", TEXT + "# revised\n")
    preview = life.build(dry_run=True)
    assert_reasons(
        preview,
        {
            "Names": "imports lib/text.py, which changed",
            "Codes": "imports lib/text.py, which changed, through lib/pkg/codes.py",
            "Both": "imports lib/text.py, which changed",
        },
    )
    before = snapshot(life)
    step = life.build()
    assert_outcome(
        life,
        before,
        step,
        rebuilt=("Names", "Codes", "Both", "WMix"),
        refreshed=("Other",),
    )
    assert check_status(life) == "succeeded"
    assert_settled(life)


@weaver_test()
def test_a_helper_in_another_item_at_the_same_path_reaches_only_its_own(life):
    edit(life, f"{STOCK}/lib/dates.py", DATES + "# revised\n")
    preview = life.build(dry_run=True)
    assert_reasons(preview, {"Items": "imports lib/dates.py, which changed"})
    before = snapshot(life)
    step = life.build()
    assert_outcome(life, before, step, rebuilt=("Items",))
    assert helper_deployed(step, "lib/dates.py", STOCK)
    assert not helper_deployed(step, "lib/dates.py")
    assert_settled(life)


@weaver_test()
def test_both_items_same_named_helpers_changed_rebuild_each_items_importers(life):
    edit(life, f"{SALES}/lib/dates.py", DATES + "# revised\n")
    edit(life, f"{STOCK}/lib/dates.py", DATES + "# also revised\n")
    before = snapshot(life)
    step = life.build()
    assert_outcome(
        life,
        before,
        step,
        rebuilt=(*DATES_REACH, "Items"),
        refreshed=("Portable",),
        kept=DATES_KEPT,
    )
    assert_settled(life)


@weaver_test()
def test_a_mention_in_a_comment_or_string_is_not_an_import(life):
    """Plain names ``lib.dates`` and a top-level ``dates``, and imports neither."""

    edit(life, f"{SALES}/lib/dates.py", DATES + "# revised\n")
    step = life.build()
    assert step.error is None, step.error
    plain = NODES["Plain"]
    assert life.content(plain.target, plain.area, plain.name) == "loaded"


# --- no_impact on a helper --------------------------------------------------------


@weaver_test()
@pytest.mark.parametrize("route", ["api", "cli", "policy", "full-name"])
def test_a_no_impact_helper_is_deployed_and_impacts_none_of_its_importers(
    life, tmp_path, route
):
    edit(life, f"{SALES}/lib/dates.py", DATES + "# revised\n")
    pattern = r"lib/dates\.py"
    if route == "api":
        options = {"no_impact": [pattern]}
    elif route == "cli":
        options = {"cli": ["--no-impact", pattern, "--yes"]}
    elif route == "policy":
        path = tmp_path / "policy.yml"
        path.write_text(f"no_impact:\n  - '{pattern}'\n", encoding="utf-8")
        options = {"build_policy": str(path)}
    else:
        options = {"no_impact": [rf"Lakehouse/Sales/{pattern}"]}

    if route == "cli":
        preview = life.build(
            items=[SALES, REPORTING], cli=["--dry-run", *options["cli"][:2]]
        )
        assert preview.cli["code"] == 0, preview.cli
        assert not preview.calls
    else:
        preview = life.build(dry_run=True, items=[SALES, REPORTING], **options)
        assert preview.error is None, preview.error
        named = reasons(preview)
        for short in ("Orders", "Both", "Ledger", "Vault"):
            assert NODES[short].name not in named, (short, named)

    helper = helper_row(life, "lib/dates.py")
    before = snapshot(life)
    step = life.build(items=[SALES, REPORTING], **options)
    if route == "cli":
        assert step.cli["code"] == 0, step.cli
    assert_outcome(life, before, step)
    assert helper_deployed(step, "lib/dates.py")
    after = helper_row(life, "lib/dates.py")
    assert after["signature"] != helper["signature"]
    assert after["build_datetime"] == helper["build_datetime"]
    assert check_status(life) == "succeeded"
    assert_settled(life)


@weaver_test()
def test_a_helper_path_two_selected_items_share_is_refused_before_work(life):
    edit(life, f"{SALES}/lib/dates.py", DATES + "# revised\n")
    before = snapshot(life)
    step = life.build(no_impact=[r"lib/dates\.py"])
    assert step.error is not None
    assert "names more than one object" in str(step.error)
    assert "Lakehouse/Sales/lib/dates.py" in str(step.error)
    assert "Lakehouse/Stock/lib/dates.py" in str(step.error)
    assert not step.calls
    assert snapshot(life) == before


@weaver_test()
def test_no_impact_on_an_unchanged_helper_between_sets_nothing_aside(life):
    """``fiscal`` did not change, so ``dates`` still reaches Ledger through it."""

    edit(life, f"{SALES}/lib/dates.py", DATES + "# revised\n")
    preview = life.build(dry_run=True, no_impact=[r"Lakehouse/Sales/lib/fiscal\.py"])
    assert_reasons(
        preview,
        {"Ledger": "imports lib/dates.py, which changed, through lib/fiscal.py"},
    )
    before = snapshot(life)
    step = life.build(no_impact=[r"Lakehouse/Sales/lib/fiscal\.py"])
    assert_outcome(
        life,
        before,
        step,
        rebuilt=DATES_REACH,
        refreshed=("Portable",),
        kept=DATES_KEPT,
    )
    assert check_status(life) == "pending"
    assert_settled(life)


@weaver_test()
def test_no_impact_on_an_importer_updates_it_in_place_and_spares_its_readers(life):
    """What it runs changed, set aside: rule 4, its data and date kept."""

    edit(life, f"{SALES}/lib/dates.py", DATES + "# revised\n")
    preview = life.build(dry_run=True, no_impact=[r"Sales\.Orders"])
    assert_reasons(
        preview,
        {
            "Orders": "imports lib/dates.py, which changed; "
            "readers not impacted, by --no-impact"
        },
    )
    before = snapshot(life)
    step = life.build(no_impact=[r"Sales\.Orders"])
    assert_outcome(
        life,
        before,
        step,
        rebuilt=("Ledger", "Close", "Both", "Audit"),
        kept=DATES_KEPT,
        in_place=("Orders",),
    )
    assert check_status(life) == "pending"
    assert_settled(life)


@weaver_test()
def test_an_importer_that_changed_itself_is_rebuilt_under_a_helper_no_impact(life):
    edit(life, f"{SALES}/lib/dates.py", DATES + "# revised\n")
    edit_node(life, "Orders")
    preview = life.build(dry_run=True, no_impact=[r"Lakehouse/Sales/lib/dates\.py"])
    assert_reasons(preview, {"Orders": "changed", "Daily": "impact from Sales.Orders"})
    before = snapshot(life)
    step = life.build(no_impact=[r"Lakehouse/Sales/lib/dates\.py"])
    assert_outcome(
        life,
        before,
        step,
        rebuilt=("Orders", "Daily", "WSum", "WMix"),
        refreshed=("Portable",),
    )
    assert_settled(life)


# --- rebuild, alone and with no_impact ---------------------------------------------------


@weaver_test()
def test_rebuild_naming_a_helper_rebuilds_what_imports_it(life):
    preview = life.build(dry_run=True, rebuild=[r"Lakehouse/Sales/lib/dates\.py"])
    assert_reasons(preview, {"Orders": "imports lib/dates.py, rebuilt by --rebuild"})
    before = snapshot(life)
    step = life.build(rebuild=[r"Lakehouse/Sales/lib/dates\.py"])
    assert_outcome(
        life,
        before,
        step,
        rebuilt=DATES_REACH,
        refreshed=("Portable",),
        kept=DATES_KEPT,
    )
    assert helper_deployed(step, "lib/dates.py")
    assert_settled(life)


@weaver_test()
def test_a_helper_edit_and_a_rebuild_of_an_unrelated_table_combine(life):
    edit(life, f"{SALES}/lib/dates.py", DATES + "# revised\n")
    before = snapshot(life)
    step = life.build(rebuild=[r"Sales\.Plain"])
    assert_outcome(
        life,
        before,
        step,
        rebuilt=(*DATES_REACH, "Plain"),
        refreshed=("Portable",),
        kept=DATES_KEPT,
    )
    assert_settled(life)


@weaver_test()
def test_rebuild_and_no_impact_on_one_importer_rebuild_it_alone(life):
    """Both: rebuilt, its date kept, its readers and pointer not impacted."""

    before = snapshot(life)
    step = life.build(rebuild=[r"Sales\.Orders"], no_impact=[r"Sales\.Orders"])
    assert_outcome(life, before, step, rebuilt=("Orders",), dated=())
    assert_settled(life)


@weaver_test()
def test_a_helper_edit_with_rebuild_and_no_impact_on_one_importer(life):
    edit(life, f"{SALES}/lib/dates.py", DATES + "# revised\n")
    before = snapshot(life)
    step = life.build(rebuild=[r"Sales\.Orders"], no_impact=[r"Sales\.Orders"])
    rebuilt = ("Orders", "Ledger", "Close", "Both", "Audit")
    assert_outcome(
        life,
        before,
        step,
        rebuilt=rebuilt,
        kept=DATES_KEPT,
        dated=(*rebuilt[1:], *DATES_KEPT),
    )
    assert_settled(life)


@weaver_test()
def test_a_build_policy_combining_rebuild_and_no_impact_on_helpers_and_tables(
    life, tmp_path
):
    path = tmp_path / "policy.yml"
    path.write_text(
        "rebuild:\n  - 'Sales\\.Orders'\n"
        "no_impact:\n  - 'Sales\\.Orders'\n  - 'Lakehouse/Sales/lib/fiscal\\.py'\n",
        encoding="utf-8",
    )
    edit(life, f"{SALES}/lib/dates.py", DATES + "# revised\n")
    preview = life.build(dry_run=True, build_policy=str(path))
    assert_reasons(
        preview,
        {
            "Orders": "rebuild in build policy; "
            "readers not impacted, by no_impact in build policy",
            "Both": "imports lib/dates.py, which changed",
            "Ledger": "imports lib/dates.py, which changed, through lib/fiscal.py",
        },
    )
    before = snapshot(life)
    step = life.build(build_policy=str(path))
    rebuilt = ("Orders", "Ledger", "Close", "Both", "Audit")
    assert_outcome(
        life,
        before,
        step,
        rebuilt=rebuilt,
        kept=DATES_KEPT,
        dated=(*rebuilt[1:], *DATES_KEPT),
    )
    assert check_status(life) == "pending"
    assert_settled(life)


# --- Prohibit rebuild and a borrowed mirror -----------------------------------------


@weaver_test()
def test_a_prohibit_rebuild_importer_is_kept_until_rebuild_names_it(life):
    edit(life, f"{SALES}/lib/dates.py", DATES + "# revised\n")
    before = snapshot(life)
    step = life.build(rebuild=[r"Sales\.Vault"], answer=True)
    assert step.asked == [(NODES["Vault"].identity,)]
    assert_outcome(
        life, before, step, rebuilt=(*DATES_REACH, "Vault"), refreshed=("Portable",)
    )
    assert_settled(life)


def borrow(life, short: str) -> None:
    """Record ``short`` as borrowed from a source estate, as Mirror leaves it."""

    from weaver.catalogue.tables import MIRROR
    from weaver.declaration.model import WeaverItemId

    node = NODES[short]
    schema, object_name = node.name.split(".")
    life.rows.setdefault(WeaverItemId("Lakehouse", "Sales"), {}).setdefault(
        MIRROR.name, []
    ).append(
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
def test_a_borrowed_protected_importer_is_materialised_without_asking(life):
    borrow(life, "Vault")
    edit(life, f"{SALES}/lib/dates.py", DATES + "# revised\n")
    step = life.build(answer=False)
    assert not step.asked
    assert step.error is None, step.error
    assert step.result.succeeded, step.statuses
    vault, audit = NODES["Vault"], NODES["Audit"]
    assert f"materialise-{vault.identity.replace('/', '--')}" in step.calls
    assert life.content(vault.target, "tables", vault.name) == "copied"
    assert life.content(audit.target, "tables", audit.name) == "empty"
    assert not life.table_rows("Mirror")
    assert_settled(life)


@weaver_test()
def test_a_borrowed_importer_under_a_helper_no_impact_stays_borrowed(life):
    borrow(life, "Vault")
    edit(life, f"{SALES}/lib/dates.py", DATES + "# revised\n")
    step = life.build(no_impact=[r"Lakehouse/Sales/lib/dates\.py"], answer=False)
    assert step.error is None, step.error
    assert not any(NODES["Vault"].identity.replace("/", "--") in c for c in step.calls)
    assert life.table_rows("Mirror")


# --- helpers added, removed, renamed and moved ---------------------------------------


@weaver_test()
def test_a_new_helper_an_importer_already_tried_reaches_it_then_its_removal(life):
    """Names imports ``lib.speed`` behind ``except ImportError``: both edits count."""

    edit(life, f"{SALES}/lib/speed.py", "def fast(value):\n    return value\n")
    preview = life.build(dry_run=True)
    assert_reasons(preview, {"Names": "imports lib/speed.py, which is new"})
    before = snapshot(life)
    step = life.build()
    assert_outcome(life, before, step, rebuilt=("Names", "WMix"), refreshed=("Other",))
    assert_settled(life)
    life.load()

    edit(life, f"{SALES}/lib/speed.py", None)
    preview = life.build(dry_run=True)
    assert_reasons(preview, {"Names": "imports lib/speed.py, which was removed"})
    before = snapshot(life)
    step = life.build()
    assert_outcome(life, before, step, rebuilt=("Names", "WMix"), refreshed=("Other",))
    assert_settled(life)


@weaver_test()
def test_a_new_helper_nothing_imports_rebuilds_nothing(life):
    edit(life, f"{SALES}/lib/spare.py", "VALUE = 1\n")
    before = snapshot(life)
    step = life.build()
    assert_outcome(life, before, step)
    assert helper_deployed(step, "lib/spare.py")
    assert_settled(life)


@weaver_test()
def test_a_removed_helper_still_imported_rebuilds_its_importers(life):
    """Codes still imports ``lib.pkg.codes`` after it moved: what it runs changed."""

    edit(life, f"{SALES}/lib/pkg/codes.py", None)
    edit(life, f"{SALES}/lib/other/codes.py", CODES)
    preview = life.build(dry_run=True)
    assert_reasons(preview, {"Codes": "imports lib/pkg/codes.py, which was removed"})
    before = snapshot(life)
    step = life.build()
    assert_outcome(life, before, step, rebuilt=("Codes",))
    assert_settled(life)


@weaver_test()
def test_a_helper_moved_between_packages_with_its_importer(life):
    edit(life, f"{SALES}/lib/pkg/codes.py", None)
    edit(
        life, f"{SALES}/lib/codes.py", CODES.replace("from .. import", "from . import")
    )
    edit(
        life,
        NODES["Codes"].path,
        python_table("Sales.Codes", "from lib.codes import code"),
    )
    preview = life.build(dry_run=True)
    assert_reasons(preview, {"Codes": "changed"})
    before = snapshot(life)
    step = life.build()
    assert_outcome(life, before, step, rebuilt=("Codes",))
    assert_settled(life)


@weaver_test()
def test_a_renamed_helper_rebuilds_the_importers_that_follow_it(life):
    edit(life, f"{SALES}/lib/text.py", None)
    edit(life, f"{SALES}/lib/words.py", TEXT)
    edit(life, f"{SALES}/lib/pkg/codes.py", CODES.replace("text", "words"))
    edit(
        life,
        NODES["Names"].path,
        python_table("Sales.Names", NAMES_IMPORTS.replace("text", "words")),
    )
    edit(
        life,
        NODES["Both"].path,
        NODES["Both"].text.replace("lib.text", "lib.words"),
    )
    preview = life.build(dry_run=True)
    assert_reasons(
        preview,
        {
            "Names": "changed",
            "Both": "changed",
            # codes.py changed its import too, and is nearer than words.py.
            "Codes": "imports lib/pkg/codes.py, which changed",
        },
    )
    before = snapshot(life)
    step = life.build()
    assert_outcome(
        life,
        before,
        step,
        rebuilt=("Names", "Codes", "Both", "WMix"),
        refreshed=("Other",),
    )
    assert_settled(life)


# --- origins -------------------------------------------------------------------------


@weaver_test()
def test_a_stale_reader_and_a_helper_reaching_one_object_name_the_nearest_root(life):
    """WMix reads Other, stale, directly, and Orders through Portable."""

    from weaver.declaration.model import WeaverItemId

    for row in life.rows[WeaverItemId("Warehouse", "Reporting")]["Registry"]:
        if row["object_name"] == "Other":
            row["build_datetime"] = "2000-01-01 00:00:00.000000"
    edit(life, f"{SALES}/lib/dates.py", DATES + "# revised\n")

    first = life.build(dry_run=True)
    again = life.build(dry_run=True)
    assert_reasons(
        first,
        {
            "Orders": "imports lib/dates.py, which changed",
            "WMix": "impact from Sales.Other",
            "WSum": f"impact from {SALES}/Tables/Sales.Orders",
        },
    )
    assert first.result.preview.to_mapping() == again.result.preview.to_mapping()

    before = snapshot(life)
    step = life.build()
    assert_outcome(
        life,
        before,
        step,
        rebuilt=DATES_REACH,
        refreshed=("Portable", "Other"),
        kept=DATES_KEPT,
    )
    assert_settled(life)


# --- an estate an older Weaver built ---------------------------------------------------


def as_built_by_0_11(life) -> None:
    """Rewrite each Python document's signatures to the combined 0.11 form."""

    from weaver.build_bundle.legacy_signatures import legacy_python_signatures
    from weaver.declaration import parse_item_repository
    from weaver.locations import Location
    from weaver.signatures import implementation_signature

    repository = parse_item_repository(Location(str(life.root)))
    older = {}
    for identity, signature in legacy_python_signatures(repository).items():
        source = repository.source_documents[identity]
        older[source.source_hash] = signature
        older[source.physical_signature] = implementation_signature(
            signature, source.implementation_version
        )
    assert older
    for tables in life.rows.values():
        for rows in tables.values():
            for row in rows:
                if str(row.get("schema_name", "")).startswith("_/"):
                    continue
                if row.get("signature") in older:
                    row["signature"] = older[row["signature"]]


@weaver_test()
def test_an_estate_0_11_built_upgrades_without_rebuilding(life):
    as_built_by_0_11(life)
    before = snapshot(life)
    step = life.build()
    assert_outcome(life, before, step)
    assert "upgrade-catalogue" in step.calls
    assert_settled(life)


@weaver_test()
def test_a_helper_edited_since_0_11_built_the_estate_rebuilds_its_importers_once(
    life,
):
    as_built_by_0_11(life)
    edit(life, f"{SALES}/lib/dates.py", DATES + "# revised\n")
    before = snapshot(life)
    step = life.build()
    # Vault's stored value matches neither form, so it changed: kept, and
    # certified with its definition, as any changed Prohibit rebuild table is.
    assert_outcome(
        life,
        before,
        step,
        rebuilt=DATES_REACH,
        refreshed=("Portable",),
        kept=DATES_KEPT,
    )
    assert (
        life.registered(NODES["Vault"].identity)["signature"]
        != (before["Vault"][0]["signature"])
    )
    assert check_status(life) == "pending"
    assert_settled(life)


# --- data beside the helpers ---------------------------------------------------------


@weaver_test()
def test_a_data_file_under_lib_is_deployed_and_rebuilds_nothing(life):
    """Only Python is imported; a data file is no helper and cannot be named."""

    edit(life, f"{SALES}/lib/rates.csv", "code,rate\nA,1\n")
    before = snapshot(life)
    step = life.build()
    assert_outcome(life, before, step)
    assert helper_deployed(step, "lib/rates.csv")
    assert_settled(life)

    edit(life, f"{SALES}/lib/rates.csv", "code,rate\nA,2\n")
    refused = life.build(no_impact=[r"lib/rates\.csv"], items=[SALES])
    assert refused.error is not None and "no object" in str(refused.error)
    before = snapshot(life)
    step = life.build()
    assert_outcome(life, before, step)
    assert helper_deployed(step, "lib/rates.csv")
    assert_settled(life)
