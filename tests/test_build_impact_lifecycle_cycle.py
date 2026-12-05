"""What Builds in sequence rebuild and keep, under ``rebuild`` and ``no_impact``.

A Build rebuilds what changed and, by impact, every installed object that
reads it. ``rebuild`` adds objects that did not change, and is the one
override of Prohibit rebuild. ``no_impact`` stops impact at the objects it
names. A Prohibit rebuild object impact reaches is kept, and impact goes no
further through it.

Every case drives the public ``weaver.build`` over one estate through the real
planner and executor (:mod:`support.build_lifecycle`), and asserts what the
estate holds afterwards: which tables and folders lost their data, whose
Registry row, LoadStatus and Bookmark were reset, which physical actions ran,
what the dry run said and why, and that the next ordinary Build plans nothing
for what was kept. The expectations below are written out by hand from the
rules above; nothing here asks the planner what it would do.
"""

from __future__ import annotations

import copy
import itertools
from dataclasses import dataclass

import pytest
from support.build_lifecycle import Lifecycle, is_sentinel
from support.weaver_test import weaver_test

SALES = "Lakehouse/Sales"
REPORTING = "Warehouse/Reporting"
TARGETS = {SALES: "Sales_LH", REPORTING: "Reporting_WH"}


# --- the estate ------------------------------------------------------------------


def python_table(object_id, deps=(), *, protected=False, changed=False):
    column = "Key" if changed else "Id"
    listed = "".join(f"  - {dep}\n" for dep in deps)
    dependencies = f"Dependencies:\n{listed}" if deps else "Dependencies: []\n"
    guard = "Prohibit rebuild: true\n" if protected else ""
    name = object_id.replace(".", "__")
    return f'''"""
Table ID: {object_id}
Description: A table.
Lineage: A source system.
Primary key: {column}
{dependencies}{guard}Schema:
  {column}: string
"""
from weaver import Table

class {name}(Table):
    def read(self):
        return [], []
'''


def folder(object_id, *, protected=False, changed=False):
    guard = "Prohibit rebuild: true\n" if protected else ""
    key = "*.txt" if changed else "*.csv"
    name = object_id.replace(".", "__")
    return f'''"""
Folder ID: {object_id}
Description: A folder.
Lineage: A source system.
File key: "{key}"
{guard}"""
from weaver import Folder

class {name}(Folder):
    def read(self):
        return self.staging_folder(), []
'''


def spark_view(object_id, dep, *, changed=False):
    value = 2 if changed else 1
    return f"""/*
View ID: {object_id}

Description: A view.

Lineage: ${dep}

Dependencies:
  - {dep}
*/
select {value} as Id from {dep}
"""


def warehouse_table(object_id, dep, *, protected=False, changed=False):
    kind = "bigint" if changed else "int"
    guard = "Prohibit rebuild: true\n\n" if protected else ""
    return f"""/*
Table ID: {object_id}

Description: A table.

Lineage: ${dep}

Primary key: Id

Dependencies:
  - {dep}

{guard}*/
select cast(Id as {kind}) as Id from {dep}
"""


def warehouse_view(object_id, dep, *, changed=False):
    value = 2 if changed else 1
    return f"""/*
View ID: {object_id}

Description: A view.

Lineage: ${dep}

Dependencies:
  - {dep}
*/
select {value} as Id from {dep}
"""


def echo():
    return (
        "from weaver import Shortcut\n\n"
        "Sales__Echo = Shortcut(\n"
        '    shortcut_type="table",\n'
        '    target_type="logical",\n'
        f'    target="{REPORTING}/Sales.WSum",\n'
        ")\n"
    )


def pointer(*, changed=False):
    source = "Sales.Solo" if changed else "Sales.A"
    return f"logical:\n  {REPORTING}/Sales.Portable: {SALES}/Tables/{source}\n"


@dataclass(frozen=True)
class Node:
    """One authored object: where it lives and how its file is written."""

    identity: str
    target: str
    area: str  # the inventory set it lives in
    name: str  # its physical name
    path: str
    write: object  # changed: bool -> file text
    data: bool = True  # holds data a rebuild drops
    pointer: bool = False


def _node(item, area, name, path, write, **flags):
    identity = (
        f"{item}/{'Files' if area == 'folders' else 'Tables'}/{name}"
        if item == SALES
        else f"{item}/{name}"
    )
    return Node(identity, TARGETS[item], area, name, f"{item}/{path}", write, **flags)


def _sales(short, deps=(), **flags):
    return _node(
        SALES,
        "tables",
        f"Sales.{short}",
        f"Tables/Sales__{short}.py",
        lambda changed: python_table(f"Sales.{short}", deps, changed=changed, **flags),
    )


NODES = {
    "Solo": _sales("Solo"),
    "A": _sales("A"),
    "B": _sales("B", ["Sales.A"]),
    "C": _sales("C", ["Sales.B"]),
    "Root": _sales("Root"),
    "Left": _sales("Left", ["Sales.Root"]),
    "Right": _sales("Right", ["Sales.Root"]),
    "Join": _sales("Join", ["Sales.Left", "Sales.Right"]),
    "P1": _sales("P1"),
    "Guard": _sales("Guard", ["Sales.P1"], protected=True),
    "P3": _sales("P3", ["Sales.Guard"]),
    "Kept": _sales("Kept", protected=True),
    "KeptChild": _sales("KeptChild", ["Sales.Kept"]),
    "Base": _sales("Base"),
    "Recent": _node(
        SALES,
        "views",
        "Sales.Recent",
        "Tables/Sales.Recent.sql",
        lambda changed: spark_view("Sales.Recent", "Sales.Base", changed=changed),
        data=False,
    ),
    "Digest": _sales("Digest", ["Sales.Recent"]),
    "Drops": _node(
        SALES,
        "folders",
        "Raw.Drops",
        "Files/Raw__Drops.py",
        lambda changed: folder("Raw.Drops", changed=changed),
    ),
    # Sales reads Reporting, which reads Sales: an item cycle, with no
    # object cycle, which Build cannot create.
    "Echo": _node(
        SALES,
        "shortcuts",
        "Sales.Echo",
        "shortcuts.py",
        lambda changed: echo(),
        data=False,
        pointer=True,
    ),
    "Back": _sales("Back", ["Sales.Echo"]),
    "Portable": _node(
        REPORTING,
        "views",
        "Sales.Portable",
        "shortcuts.yml",
        lambda changed: pointer(changed=changed),
        data=False,
        pointer=True,
    ),
    "WSum": _node(
        REPORTING,
        "tables",
        "Sales.WSum",
        "Sales.WSum.sql",
        lambda changed: warehouse_table(
            "Sales.WSum", "Sales.Portable", changed=changed
        ),
    ),
    "WLive": _node(
        REPORTING,
        "views",
        "Sales.WLive",
        "Sales.WLive.sql",
        lambda changed: warehouse_view("Sales.WLive", "Sales.WSum", changed=changed),
        data=False,
    ),
    "WGuard": _node(
        REPORTING,
        "tables",
        "Sales.WGuard",
        "Sales.WGuard.sql",
        lambda changed: warehouse_table(
            "Sales.WGuard", "Sales.WSum", protected=True, changed=changed
        ),
    ),
    "WTail": _node(
        REPORTING,
        "views",
        "Sales.WTail",
        "Sales.WTail.sql",
        lambda changed: warehouse_view("Sales.WTail", "Sales.WGuard", changed=changed),
        data=False,
    ),
}

PROTECTED = {"Guard", "Kept", "WGuard"}


def project(changed=()) -> dict[str, str]:
    files = {
        f"{SALES}/schemas/Sales.yml": "Schema ID: Sales\nDescription: Sales.\n",
        f"{SALES}/schemas/Raw.yml": "Schema ID: Raw\nDescription: Raw files.\n",
        f"{REPORTING}/schemas/Sales.yml": "Schema ID: Sales\nDescription: Sales.\n",
    }
    for short, node in NODES.items():
        files[node.path] = node.write(short in changed)
    return files


# --- one settled estate, copied into every case --------------------------------


def settle(tmp_path_factory):
    """The estate after one Build of everything and one load."""

    monkeypatch = pytest.MonkeyPatch()
    try:
        life = Lifecycle(
            tmp_path_factory.mktemp("settled") / "repo",
            project(),
            monkeypatch,
            targets=TARGETS,
        )
        first = life.build()
        assert first.error is None and first.result.succeeded
        life.load()
        return copy.deepcopy((life.rows, life.physical, life.contents))
    finally:
        monkeypatch.undo()


def fresh(settled, tmp_path, monkeypatch) -> Lifecycle:
    """A copy of the settled estate for one case."""

    estate = Lifecycle(tmp_path / "repo", project(), monkeypatch, targets=TARGETS)
    estate.rows, estate.physical, estate.contents = copy.deepcopy(settled)
    return estate


@pytest.fixture(scope="module")
def settled(tmp_path_factory):
    return settle(tmp_path_factory)


@pytest.fixture
def life(settled, tmp_path, monkeypatch):
    return fresh(settled, tmp_path, monkeypatch)


def change(life, *shorts) -> None:
    for short in shorts:
        node = NODES[short]
        life.edit(node.path, node.write(True))


# --- what each case asserts -------------------------------------------------------


@dataclass
class Snapshot:
    """What the estate held for every authored object before a Build."""

    registry: dict
    status: dict
    content: dict


def snapshot(life) -> Snapshot:
    return Snapshot(
        registry={
            s: copy.deepcopy(life.registered(n.identity)) for s, n in NODES.items()
        },
        status={s: life.status(n.identity) for s, n in NODES.items()},
        content={s: life.content(n.target, n.area, n.name) for s, n in NODES.items()},
    )


def effects_by_name(step) -> dict[str, list]:
    found: dict[str, list] = {}
    for effect in step.result.preview.effects:
        found.setdefault(effect.name, []).append(effect)
    return found


def object_actions(step, short) -> list[str]:
    node = NODES[short]
    slug = node.identity.replace("/", "--")
    return [
        call
        for call in step.calls
        if call.endswith(f"-{slug}") and not call.startswith("managed-drop-")
    ]


def assert_outcome(
    life, before, step, *, rebuilt=(), refreshed=(), kept=(), in_place=()
):
    """Every authored object is rebuilt, refreshed, updated in place, or untouched.

    ``rebuilt`` lose their data and are certified again with LoadStatus Pending
    and the bookmark reset; ``refreshed`` pointers are re-dated and hold no
    data; ``in_place`` keep their data, run state and build datetime while
    their Registry row is re-signed, and only their shape check runs against
    them; everything else keeps its data, Registry row and run state exactly.
    ``kept`` must also be named in the dry run's Keep group.
    """

    assert step.error is None, step.error
    assert step.result.succeeded, step.statuses
    for short, node in NODES.items():
        row = life.registered(node.identity)
        old = before.registry[short]
        assert row is not None, f"{short} is no longer certified"
        if short in in_place:
            assert row["signature"] != old["signature"], short
            assert row["build_datetime"] == old["build_datetime"], short
            assert life.content(node.target, node.area, node.name) == "loaded", short
            assert life.status(node.identity) == before.status[short], short
            assert all(
                call.startswith("verify-") for call in object_actions(step, short)
            ), (short, step.calls)
            continue
        if short in rebuilt or short in refreshed:
            assert row["build_datetime"] != old["build_datetime"], short
            if node.data:
                assert life.content(node.target, node.area, node.name) == "empty", short
                result, bookmark = life.status(node.identity)
                assert result == "pending", short
                assert is_sentinel(bookmark), short
                assert object_actions(step, short), (short, step.calls)
        else:
            assert row == old, f"{short} was re-certified"
            if node.data:
                assert life.content(node.target, node.area, node.name) == "loaded", (
                    short
                )
                assert life.status(node.identity) == before.status[short], short
            assert not object_actions(step, short), short


def assert_previewed(preview, *, reasons=None, kept=None):
    """The dry run names each object with why it is rebuilt or kept."""

    from weaver.dry_run import DROPPED_DATA, KEPT, UPDATED

    named = effects_by_name(preview)
    for short, reason in (reasons or {}).items():
        effects = named.get(NODES[short].name, [])
        assert effects, f"{short} is not in the dry run"
        assert any(e.reason and reason in e.reason for e in effects), (
            short,
            [e.reason for e in effects],
        )
        assert any(e.consequence in (DROPPED_DATA, UPDATED) for e in effects), short
    for short, reason in (kept or {}).items():
        effects = named.get(NODES[short].name, [])
        assert any(e.consequence == KEPT for e in effects), (short, effects)
        assert any(
            reason in " ".join(filter(None, (e.detail, e.reason))) for e in effects
        ), (short, effects)


def assert_settled(life):
    """The next ordinary Build plans no work for any authored object."""

    step = life.build(dry_run=True)
    assert step.error is None, step.error
    built = {str(identity) for identity in step.selection.selected_for_build}
    authored = {node.identity for node in NODES.values()}
    assert not built & authored, sorted(built & authored)
    return step


# --- the generated matrix: one object, its own cause, its own cut --------------------

#: What impact reaches from each object, by hand: the objects rebuilt, the
#: pointers refreshed in place, and the Prohibit rebuild objects kept.
REACH = {
    "Solo": ((), (), ()),
    "B": (("C",), (), ()),
    "Root": (("Left", "Right", "Join"), (), ()),
    "Base": (("Recent", "Digest"), (), ()),
    "Recent": (("Digest",), (), ()),
    "Drops": ((), (), ()),
    "Back": ((), (), ()),
    "A": (("B", "C", "WSum", "WLive", "Back"), ("Portable", "Echo"), ("WGuard",)),
    "WSum": (("WLive", "Back"), ("Echo",), ("WGuard",)),
    "WLive": ((), (), ()),
    "Portable": (("WSum", "WLive", "Back"), ("Echo",), ("WGuard",)),
    "P1": ((), (), ("Guard",)),
}

#: The pointers standing directly on an object.
ON = {"A": ("Portable",), "WSum": ("Echo",)}

CAUSES = ("changed", "rebuild")
CUTS = ("none", "self")


@dataclass(frozen=True)
class Single:
    subject: str
    cause: str
    cut: str

    @property
    def id(self) -> str:
        return f"{self.subject}-{self.cause}-cut_{self.cut}"


#: A changed object a cut alone names is updated in place, redefined or
#: refused: :func:`test_a_changed_object_its_own_cut_alone_names` holds those.
SINGLES = [
    Single(subject, cause, cut)
    for subject, cause, cut in itertools.product(REACH, CAUSES, CUTS)
    if (cause, cut) != ("changed", "self")
]


def _arguments(case: Single) -> dict:
    name = NODES[case.subject].name
    arguments = {}
    if case.cause == "rebuild":
        arguments["rebuild"] = [name]
    if case.cut == "self":
        arguments["no_impact"] = [name]
    return arguments


@weaver_test()
@pytest.mark.parametrize("case", SINGLES, ids=lambda case: case.id)
def test_one_object_its_cause_and_its_cut(life, case):
    if case.cause == "changed":
        change(life, case.subject)
    arguments = _arguments(case)
    descendants, pointers, guarded = REACH[case.subject]
    if case.cut == "self":
        descendants, guarded = (), ()
        # A pointer standing directly on a cut object is refreshed in place,
        # so it reads the rebuilt object; impact stops beyond it.
        pointers = tuple(p for p in pointers if p in ON.get(case.subject, ()))
    subject = NODES[case.subject]
    cause = "changed" if case.cause == "changed" else "--rebuild"
    origin = NODES[case.subject].name if not subject.pointer else "Sales.Portable"

    preview = life.build(dry_run=True, **arguments)
    assert preview.error is None, preview.error
    reasons = {case.subject: cause}
    reasons.update({short: "impact from" for short in descendants})
    assert_previewed(
        preview,
        reasons=reasons,
        kept={short: "Prohibit rebuild" for short in guarded},
    )
    if case.cut == "self":
        assert "impact stops here" in " ".join(
            e.reason or "" for e in effects_by_name(preview)[subject.name]
        )
    if descendants and case.cut == "none":
        first = descendants[0]
        assert (
            any(
                e.reason == f"impact from {origin}"
                for e in effects_by_name(preview)[NODES[first].name]
            )
            or NODES[first].identity.split("/")[1] != subject.identity.split("/")[1]
        )

    before = snapshot(life)
    step = life.build(**arguments)
    assert_outcome(
        life,
        before,
        step,
        rebuilt=(case.subject, *descendants),
        refreshed=pointers,
        kept=guarded,
    )
    assert_settled(life)


@weaver_test()
@pytest.mark.parametrize("subject", list(REACH))
def test_an_unchanged_object_cut_or_not_is_left_alone(life, subject):
    before = snapshot(life)
    step = life.build(no_impact=[NODES[subject].name])
    assert_outcome(life, before, step)
    assert not step.result.selection.selected_for_drop


#: What a cut alone does to each object that changed itself, by hand. A
#: Lakehouse Table's change here is its primary key, which the plan refuses.
#: A Warehouse table's is a column type, which only Fabric's shape check sees;
#: here that check passes, so it is updated in place. A pointer on an object
#: updated in place is left alone, because nothing it reads was rebuilt.
OWN_CUT = {
    "Solo": "refused",
    "B": "refused",
    "Root": "refused",
    "Base": "refused",
    "A": "refused",
    "P1": "refused",
    "Back": "refused",
    "Drops": "in place",
    "WSum": "in place",
    "Recent": "redefined",
    "WLive": "redefined",
    "Portable": "repointed",
}


@weaver_test()
@pytest.mark.parametrize("subject", list(REACH))
def test_a_changed_object_its_own_cut_alone_names(life, subject):
    assert set(OWN_CUT) == set(REACH)
    change(life, subject)
    name = NODES[subject].name
    preview = life.build(dry_run=True, no_impact=[name])
    before = snapshot(life)
    if OWN_CUT[subject] == "refused":
        assert "cannot be updated in place" in str(preview.error), preview.error
        step = life.build(no_impact=[name])
        assert "cannot be updated in place" in str(step.error), step.error
        assert not step.calls, step.calls
        after = snapshot(life)
        assert after == before
        return
    assert preview.error is None, preview.error
    assert not any(
        effect.consequence == "dropped_data"
        for effect in preview.result.preview.effects
    ), preview.result.preview.effects
    step = life.build(no_impact=[name])
    if OWN_CUT[subject] == "in place":
        assert_previewed(
            preview, reasons={subject: "updated in place by --no-impact (data kept)"}
        )
        assert_outcome(life, before, step, in_place=(subject,))
    elif OWN_CUT[subject] == "redefined":
        assert_previewed(
            preview, reasons={subject: "redefined in place by --no-impact"}
        )
        assert_outcome(life, before, step, rebuilt=(subject,))
    else:
        assert_previewed(preview, reasons={subject: "impact stops here by --no-impact"})
        assert_outcome(life, before, step, refreshed=(subject,))
    assert_settled(life)


@weaver_test()
def test_a_cross_item_pointer_on_an_object_updated_in_place_is_left_alone(life):
    """Portable in Reporting points at Sales.A. A described-only change to A
    under a cut alone keeps A's data and build datetime, so Portable and
    everything reading it stay as they are, now and in the next Build."""

    node = NODES["A"]
    life.edit(node.path, node.write(False).replace("A table.", "Revised."))
    preview = life.build(dry_run=True, no_impact=[node.name])
    assert_previewed(
        preview, reasons={"A": "updated in place by --no-impact (data kept)"}
    )
    assert "Sales.Portable" not in {e.name for e in preview.result.preview.effects}
    before = snapshot(life)
    step = life.build(no_impact=[node.name])
    assert_outcome(life, before, step, in_place=("A",))
    assert_settled(life)
