"""Every directive, object state, kind and route a Build can be given.

How an object named in ``rebuild`` and/or ``no_impact`` is treated:

==========  ===================================================  ============
Named in    Itself                                               Downstream
==========  ===================================================  ============
neither     rebuilt if changed                                   full impact
rebuild     dropped and rebuilt, as if its signature changed     full impact
no_impact   metadata and procedures only: its data is kept       not impacted
both        dropped and rebuilt                                  not impacted
==========  ===================================================  ============

:data:`EXPECTED` writes out, by hand, what each cell does to the object and to
its readers. A cell that cannot occur names why in :data:`NOT_APPLICABLE`, and
is kept in the table so a missing cell is visible. Each cell runs once per
route: command-line flags, a build policy file, and a bundle-only Build whose
frozen directives install carries out.

Every cell drives the public ``weaver.build`` through the real planner and
executor (:mod:`support.build_lifecycle`) and asserts what happened to the
object and its readers, the dry run's reason in text and JSON, and that no
``dropped_data`` effect names an object whose data the design keeps. Nothing
here asks the planner what it would do.

A shape a query infers is known only to the engine, so a Warehouse table's
shape change is caught by the in-place check Fabric runs first. Here that
check's refusal is the executor's failure, and the cell proves what Weaver
decides around it: the check is planned, runs before everything else, and a
refusal leaves the whole estate and catalogue as they were. The hosted
lifecycle tests prove the check itself.
"""

from __future__ import annotations

import copy
import itertools
import json
from dataclasses import dataclass

import pytest
from support.build_lifecycle import Lifecycle, is_sentinel
from support.weaver_test import weaver_test

SALES = "Lakehouse/Sales"
REPORTING = "Warehouse/Reporting"
TARGETS = {SALES: "Sales_LH", REPORTING: "Reporting_WH"}

HELPER = "def tidy(value):\n    return value\n"


# --- the estate ------------------------------------------------------------------


def python_table(
    object_id,
    deps=(),
    *,
    protected=False,
    imports="",
    described="A table.",
    key="Id",
):
    listed = "".join(f"  - {dep}\n" for dep in deps)
    dependencies = f"Dependencies:\n{listed}" if deps else "Dependencies: []\n"
    guard = "Prohibit rebuild: true\n" if protected else ""
    name = object_id.replace(".", "__")
    return f'''"""
Table ID: {object_id}
Description: {described}
Lineage: A source system.
Primary key: {key}
{dependencies}{guard}Schema:
  {key}: string
"""
{imports}from weaver import Table

class {name}(Table):
    def read(self):
        return [], []
'''


def spark_view(*, described="A view.", extra=False):
    columns = "Id, 2 as Extra" if extra else "Id"
    return f"""/*
View ID: Sales.V

Description: {described}

Lineage: $Sales.Up

Dependencies:
  - Sales.Up
*/
select {columns} from Sales.Up
"""


def warehouse_table(*, described="A table.", kind="int"):
    return f"""/*
Table ID: Sales.W

Description: {described}

Lineage: $Sales.P

Primary key: Id

Dependencies:
  - Sales.P
*/
select cast(Id as {kind}) as Id from Sales.P
"""


def warehouse_view():
    return """/*
View ID: Sales.WR

Description: A view.

Lineage: $Sales.W

Dependencies:
  - Sales.W
*/
select Id from Sales.W
"""


def pointer(source="Sales.Up"):
    return f"logical:\n  {REPORTING}/Sales.P: {SALES}/Tables/{source}\n"


@dataclass(frozen=True)
class Node:
    identity: str
    target: str
    area: str
    name: str
    path: str
    data: bool = True


def _sales(short, area="tables", path=None, data=True):
    folder = "Files" if area == "folders" else "Tables"
    return Node(
        f"{SALES}/{folder}/Sales.{short}",
        TARGETS[SALES],
        area,
        f"Sales.{short}",
        f"{SALES}/{path or f'Tables/Sales__{short}.py'}",
        data,
    )


def _reporting(short, area, path, data=True):
    return Node(
        f"{REPORTING}/Sales.{short}",
        TARGETS[REPORTING],
        area,
        f"Sales.{short}",
        f"{REPORTING}/{path}",
        data,
    )


NODES = {
    "Up": _sales("Up"),
    "Alt": _sales("Alt"),
    "T": _sales("T"),
    "TR": _sales("TR"),
    "G": _sales("G"),
    "GR": _sales("GR"),
    "V": _sales("V", "views", "Tables/Sales.V.sql", data=False),
    "VR": _sales("VR"),
    "I": _sales("I"),
    "IR": _sales("IR"),
    "P": _reporting("P", "views", "shortcuts.yml", data=False),
    "W": _reporting("W", "tables", "Sales.W.sql"),
    "WR": _reporting("WR", "views", "Sales.WR.sql", data=False),
}
HELPER_PATH = f"{SALES}/lib/h.py"


def project(**edits) -> dict[str, str]:
    """The project, with ``edits`` naming a node's new text or the helper's."""

    files = {
        f"{SALES}/schemas/Sales.yml": "Schema ID: Sales\nDescription: Sales.\n",
        f"{REPORTING}/schemas/Sales.yml": "Schema ID: Sales\nDescription: Sales.\n",
        HELPER_PATH: HELPER,
        NODES["Up"].path: python_table("Sales.Up"),
        NODES["Alt"].path: python_table("Sales.Alt"),
        NODES["T"].path: python_table("Sales.T", ["Sales.Up"]),
        NODES["TR"].path: python_table("Sales.TR", ["Sales.T"]),
        NODES["G"].path: python_table("Sales.G", ["Sales.Up"], protected=True),
        NODES["GR"].path: python_table("Sales.GR", ["Sales.G"]),
        NODES["V"].path: spark_view(),
        NODES["VR"].path: python_table("Sales.VR", ["Sales.V"]),
        NODES["I"].path: python_table(
            "Sales.I", ["Sales.Up"], imports="from lib.h import tidy\n"
        ),
        NODES["IR"].path: python_table("Sales.IR", ["Sales.I"]),
        NODES["P"].path: pointer(),
        NODES["W"].path: warehouse_table(),
        NODES["WR"].path: warehouse_view(),
    }
    files.update(edits)
    return files


# --- the axes --------------------------------------------------------------------

DIRECTIVES = ("neither", "rebuild", "no_impact", "both")
STATES = ("metadata", "shape", "reached", "untouched")
KINDS = (
    "lakehouse_table",
    "warehouse_table",
    "view",
    "prohibit_rebuild",
    "pointer",
    "helper",
    "importer",
    "semantic_model",
)
ROUTES = ("flags", "policy", "bundle")

#: The node each kind's cells name, and the readers of it whose fate they assert.
SUBJECT = {
    "lakehouse_table": ("T", ("TR",)),
    "warehouse_table": ("W", ("WR",)),
    "view": ("V", ("VR",)),
    "prohibit_rebuild": ("G", ("GR",)),
    "pointer": ("P", ("W", "WR")),
    "helper": (None, ("I", "IR")),
    "importer": ("I", ("IR",)),
}

#: What each state edits before the Build. ``None``: nothing.
EDITS = {
    ("lakehouse_table", "metadata"): {
        NODES["T"].path: python_table("Sales.T", ["Sales.Up"], described="Revised.")
    },
    ("lakehouse_table", "shape"): {
        NODES["T"].path: python_table("Sales.T", ["Sales.Up"], key="Key")
    },
    ("warehouse_table", "metadata"): {
        NODES["W"].path: warehouse_table(described="Revised.")
    },
    ("warehouse_table", "shape"): {NODES["W"].path: warehouse_table(kind="bigint")},
    ("view", "metadata"): {NODES["V"].path: spark_view(described="Revised.")},
    ("view", "shape"): {NODES["V"].path: spark_view(extra=True)},
    ("prohibit_rebuild", "metadata"): {
        NODES["G"].path: python_table(
            "Sales.G", ["Sales.Up"], protected=True, described="Revised."
        )
    },
    ("prohibit_rebuild", "shape"): {
        NODES["G"].path: python_table("Sales.G", ["Sales.Up"], protected=True, key="Key")
    },
    ("pointer", "metadata"): {NODES["P"].path: pointer("Sales.Alt")},
    ("helper", "metadata"): {HELPER_PATH: HELPER + "# revised\n"},
    ("importer", "metadata"): {HELPER_PATH: HELPER + "# revised\n"},
}
REACHED = {NODES["Up"].path: python_table("Sales.Up", described="Revised.")}

# Outcomes for the object itself.
REBUILT = "dropped and rebuilt"
IN_PLACE = "updated in place, data kept"
REDEFINED = "redefined in place"
HELD = "held"
KEPT = "kept by Prohibit rebuild"
UNTOUCHED = "untouched"
REFUSED = "refused before any work"
CHECKED = "refused by the in-place shape check, before any work"
REPOINTED = "repointed or refreshed in place"
DEPLOYED = "deployed"

R, N = True, False  # readers impacted, or not

#: (kind, state) -> {directive: (what happens to it, are its readers impacted)}
EXPECTED = {
    ("lakehouse_table", "metadata"): {
        "neither": (REBUILT, R),
        "rebuild": (REBUILT, R),
        "no_impact": (IN_PLACE, N),
        "both": (REBUILT, N),
    },
    ("lakehouse_table", "shape"): {
        "neither": (REBUILT, R),
        "rebuild": (REBUILT, R),
        "no_impact": (REFUSED, N),
        "both": (REBUILT, N),
    },
    ("lakehouse_table", "reached"): {
        "neither": (REBUILT, R),
        "rebuild": (REBUILT, R),
        "no_impact": (HELD, N),
        "both": (REBUILT, N),
    },
    ("lakehouse_table", "untouched"): {
        "neither": (UNTOUCHED, N),
        "rebuild": (REBUILT, R),
        "no_impact": (UNTOUCHED, N),
        "both": (REBUILT, N),
    },
    ("warehouse_table", "metadata"): {
        "neither": (REBUILT, R),
        "rebuild": (REBUILT, R),
        "no_impact": (IN_PLACE, N),
        "both": (REBUILT, N),
    },
    ("warehouse_table", "shape"): {
        "neither": (REBUILT, R),
        "rebuild": (REBUILT, R),
        "no_impact": (CHECKED, N),
        "both": (REBUILT, N),
    },
    ("warehouse_table", "reached"): {
        "neither": (REBUILT, R),
        "rebuild": (REBUILT, R),
        "no_impact": (HELD, N),
        "both": (REBUILT, N),
    },
    ("warehouse_table", "untouched"): {
        "neither": (UNTOUCHED, N),
        "rebuild": (REBUILT, R),
        "no_impact": (UNTOUCHED, N),
        "both": (REBUILT, N),
    },
    ("view", "metadata"): {
        "neither": (REBUILT, R),
        "rebuild": (REBUILT, R),
        "no_impact": (REDEFINED, N),
        "both": (REBUILT, N),
    },
    ("view", "shape"): {
        "neither": (REBUILT, R),
        "rebuild": (REBUILT, R),
        "no_impact": (REDEFINED, N),
        "both": (REBUILT, N),
    },
    ("view", "reached"): {
        "neither": (REBUILT, R),
        "rebuild": (REBUILT, R),
        "no_impact": (HELD, N),
        "both": (REBUILT, N),
    },
    ("view", "untouched"): {
        "neither": (UNTOUCHED, N),
        "rebuild": (REBUILT, R),
        "no_impact": (UNTOUCHED, N),
        "both": (REBUILT, N),
    },
    ("prohibit_rebuild", "metadata"): {
        "neither": (KEPT, N),
        "rebuild": (REBUILT, R),
        "no_impact": (IN_PLACE, N),
        "both": (REBUILT, N),
    },
    ("prohibit_rebuild", "shape"): {
        "neither": (KEPT, N),
        "rebuild": (REBUILT, R),
        "no_impact": (REFUSED, N),
        "both": (REBUILT, N),
    },
    ("prohibit_rebuild", "reached"): {
        "neither": (KEPT, N),
        "rebuild": (REBUILT, R),
        "no_impact": (HELD, N),
        "both": (REBUILT, N),
    },
    ("prohibit_rebuild", "untouched"): {
        "neither": (UNTOUCHED, N),
        "rebuild": (REBUILT, R),
        "no_impact": (UNTOUCHED, N),
        "both": (REBUILT, N),
    },
    ("pointer", "metadata"): {
        "neither": (REPOINTED, R),
        "rebuild": (REPOINTED, R),
        "no_impact": (REPOINTED, N),
        "both": (REPOINTED, N),
    },
    ("pointer", "reached"): {
        "neither": (REPOINTED, R),
        "rebuild": (REPOINTED, R),
        "no_impact": (REPOINTED, N),
        "both": (REPOINTED, N),
    },
    ("pointer", "untouched"): {
        "neither": (UNTOUCHED, N),
        "rebuild": (REPOINTED, R),
        "no_impact": (UNTOUCHED, N),
        "both": (REPOINTED, N),
    },
    ("helper", "metadata"): {
        "neither": (DEPLOYED, R),
        "rebuild": (DEPLOYED, R),
        "no_impact": (DEPLOYED, N),
        "both": (DEPLOYED, N),
    },
    ("helper", "untouched"): {
        "neither": (UNTOUCHED, N),
        "rebuild": (DEPLOYED, R),
        "no_impact": (UNTOUCHED, N),
        "both": (DEPLOYED, N),
    },
    ("importer", "metadata"): {
        "neither": (REBUILT, R),
        "rebuild": (REBUILT, R),
        "no_impact": (IN_PLACE, N),
        "both": (REBUILT, N),
    },
    ("importer", "reached"): {
        "neither": (REBUILT, R),
        "rebuild": (REBUILT, R),
        "no_impact": (HELD, N),
        "both": (REBUILT, N),
    },
    ("importer", "untouched"): {
        "neither": (UNTOUCHED, N),
        "rebuild": (REBUILT, R),
        "no_impact": (UNTOUCHED, N),
        "both": (REBUILT, N),
    },
}

#: Cells that cannot occur, and why.
NOT_APPLICABLE = {
    ("pointer", "shape"): (
        "a pointer has no shape of its own: it presents its source's, so its "
        "only change is where it points (the metadata row)"
    ),
    ("helper", "shape"): "a lib/ helper is Python code with no physical shape",
    ("helper", "reached"): (
        "a lib/ helper is no graph node, so no impact reaches it; it changes "
        "only when its own bytes do"
    ),
    ("importer", "shape"): (
        "an importer's own shape change is a change to its own document, the "
        "lakehouse_table row; here the change is the helper it runs"
    ),
    **{
        ("semantic_model", state): (
            "rebuild and no_impact cannot name a semantic model: every Build "
            "deploys every selected model, so it is not a candidate"
        )
        for state in STATES
    },
}


@dataclass(frozen=True)
class Cell:
    kind: str
    state: str
    directive: str
    route: str

    @property
    def id(self) -> str:
        return f"{self.kind}-{self.state}-{self.directive}-{self.route}"


CELLS = [Cell(*axes) for axes in itertools.product(KINDS, STATES, DIRECTIVES, ROUTES)]


@weaver_test()
def test_the_matrix_names_every_cell_once():
    """Every (kind, state) is expected or not applicable, never both or neither."""

    pairs = set(itertools.product(KINDS, STATES))
    assert set(EXPECTED) | set(NOT_APPLICABLE) == pairs
    assert not set(EXPECTED) & set(NOT_APPLICABLE)
    assert all(set(row) == set(DIRECTIVES) for row in EXPECTED.values())


# --- one settled estate, copied into every cell --------------------------------


@pytest.fixture(scope="module")
def settled(tmp_path_factory):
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
        return copy.deepcopy((life.rows, life.physical, life.contents))
    finally:
        monkeypatch.undo()


@pytest.fixture
def life(settled, tmp_path, monkeypatch):
    estate = Lifecycle(tmp_path / "repo", project(), monkeypatch, targets=TARGETS)
    estate.rows, estate.physical, estate.contents = copy.deepcopy(settled)
    return estate


def snapshot(life) -> dict:
    return {
        short: (
            copy.deepcopy(life.registered(node.identity)),
            life.status(node.identity),
            life.content(node.target, node.area, node.name),
        )
        for short, node in NODES.items()
    }


# --- how a route says it -------------------------------------------------------------


def named(cell: Cell) -> str:
    subject, _readers = SUBJECT[cell.kind]
    return "lib/h.py" if subject is None else NODES[subject].name


def labels(cell: Cell) -> tuple[str, str]:
    if cell.route == "policy":
        return "rebuild in build policy", "no_impact in build policy"
    return "--rebuild", "--no-impact"


def directives(cell: Cell) -> dict[str, list[str]]:
    name = named(cell)
    return {
        "rebuild": [name] if cell.directive in ("rebuild", "both") else [],
        "no_impact": [name] if cell.directive in ("no_impact", "both") else [],
    }


def options(cell: Cell, tmp_path) -> dict:
    """The keyword arguments a Python Build takes for this cell's route."""

    given = {key: value for key, value in directives(cell).items() if value}
    if cell.route != "policy" or not given:
        return given
    path = tmp_path / "policy.yml"
    path.write_text(
        "".join(
            f"{key}:\n" + "".join(f"  - '{value}'\n" for value in values)
            for key, values in given.items()
        ),
        encoding="utf-8",
    )
    return {"build_policy": str(path)}


def flags(cell: Cell) -> list[str]:
    found = []
    for key, values in directives(cell).items():
        flag = "--rebuild" if key == "rebuild" else "--no-impact"
        for value in values:
            found.extend([flag, value])
    return found


def run(life, cell: Cell, tmp_path, *, fail=None):
    """Build the cell through its route; the step that changed the estate."""

    if cell.route == "flags":
        return life.build(
            cli=[*flags(cell), "--non-interactive", "--yes"], fail=fail
        )
    given = options(cell, tmp_path)
    if cell.route == "policy":
        return life.build(answer=True, fail=fail, **given)
    bundle = tmp_path / "bundle"
    written = life.build(
        bundle_only=True, bundle_path=str(bundle), answer=True, **given
    )
    if written.error is not None:
        return written
    assert bundle.exists()
    return life.install(bundle, fail=fail)


def failed(step) -> str | None:
    if step.error is not None:
        return str(step.error)
    if step.cli is not None and step.cli["code"] != 0:
        return step.cli["stdout"] + step.cli["stderr"]
    return None


# --- what a cell asserts ----------------------------------------------------------


def expected_reason(cell: Cell, outcome: str) -> str | None:
    """A fragment the subject's dry-run line carries, by the design's words."""

    rebuild, cut = labels(cell)
    if outcome == IN_PLACE or outcome == CHECKED:
        return f"updated in place by {cut} (data kept)"
    if outcome == REDEFINED:
        return f"redefined in place by {cut}"
    if outcome == HELD:
        return cut
    if outcome == KEPT:
        return "Prohibit rebuild"
    if outcome in (REBUILT, REPOINTED):
        if cell.state == "reached" and cell.directive == "no_impact":
            return cut
        if cell.directive in ("rebuild", "both"):
            reason = rebuild
        elif cell.state == "reached":
            return "impact from"
        elif cell.kind == "importer":
            reason = "imports lib/h.py, which changed"
        else:
            reason = "changed"
        if cell.directive == "both":
            return f"{reason}; impact stops here by {cut}"
        return reason
    return None


def effects(step) -> list[dict]:
    return [effect.to_mapping() for effect in step.result.preview.effects]


def said(effect: dict) -> str:
    """What a dry-run line says about why: its reason and its detail."""

    return " ".join(filter(None, (effect.get("reason"), effect.get("detail"))))


def assert_dry_run(life, cell, tmp_path, outcome, readers_impacted):
    preview = life.build(dry_run=True, **options(cell, tmp_path))
    subject, readers = SUBJECT[cell.kind]
    if outcome == REFUSED:
        assert preview.error is not None, "the dry run planned a refused cell"
        assert "cannot be updated in place" in str(preview.error)
        return
    assert preview.error is None, preview.error
    text = str(preview.result)
    mapped = effects(preview)
    keeps_data = outcome in (IN_PLACE, CHECKED, HELD, KEPT, UNTOUCHED, DEPLOYED)
    if subject is not None:
        name = NODES[subject].name
        own = [e for e in mapped if e["name"] == name]
        reason = expected_reason(cell, outcome)
        if reason is not None:
            assert any(reason in said(e) for e in own), (reason, own)
            assert reason in text, (reason, text)
        if keeps_data:
            assert not any(e["consequence"] == "dropped_data" for e in own), own
        if outcome in (IN_PLACE, CHECKED):
            assert any(
                e["consequence"] == "updated" and e["detail"] == "content kept"
                for e in own
            ), own
        if outcome == UNTOUCHED:
            assert not own, own
    if cell.kind == "helper" and outcome == DEPLOYED and not readers_impacted:
        importer = [e for e in mapped if e["name"] == NODES["I"].name]
        assert importer and all(e["consequence"] == "kept" for e in importer)
    for reader in readers if not readers_impacted else ():
        node = NODES[reader]
        assert not any(
            e["name"] == node.name and e["consequence"] == "dropped_data"
            for e in mapped
        ), (reader, mapped)
    if cell.route == "flags":
        shown = life.build(cli=["--dry-run", "--json", *flags(cell)])
        assert shown.cli["code"] == 0, shown.cli
        document = json.loads(shown.cli["stdout"])
        found = [
            e for e in document["preview"]["effects"] if subject and e["name"] == name
        ]
        reason = expected_reason(cell, outcome) if subject else None
        if reason is not None:
            assert any(reason in said(e) for e in found), found
        if keeps_data:
            assert not any(e["consequence"] == "dropped_data" for e in found)


def assert_rebuilt(life, before, short, step):
    node = NODES[short]
    row, _status, _content = before[short]
    now = life.registered(node.identity)
    assert now is not None, f"{short} is no longer certified"
    assert now["build_datetime"] != row["build_datetime"], f"{short} was not rebuilt"
    if node.data:
        assert life.content(node.target, node.area, node.name) == "empty", short
        result, bookmark = life.status(node.identity)
        assert result == "pending" and is_sentinel(bookmark), short


def assert_data_kept(life, before, short):
    node = NODES[short]
    _row, status, content = before[short]
    assert life.content(node.target, node.area, node.name) == content == "loaded"
    assert life.status(node.identity) == status, short


def assert_untouched(life, before, short):
    node = NODES[short]
    row, status, content = before[short]
    assert life.registered(node.identity) == row, f"{short} was re-certified"
    assert life.status(node.identity) == status, short
    assert life.content(node.target, node.area, node.name) == content, short


def assert_settled(life):
    step = life.build(dry_run=True)
    assert step.error is None, step.error
    built = {str(identity) for identity in step.selection.selected_for_build}
    authored = {node.identity for node in NODES.values()}
    assert not built & authored, sorted(built & authored)


@weaver_test()
@pytest.mark.parametrize("cell", CELLS, ids=lambda cell: cell.id)
def test_a_directive_on_an_object_in_one_state_by_one_route(life, cell, tmp_path):
    reason = NOT_APPLICABLE.get((cell.kind, cell.state))
    if reason is not None:
        pytest.skip(f"not applicable: {reason}")
    outcome, readers_impacted = EXPECTED[(cell.kind, cell.state)][cell.directive]
    edits = (
        REACHED if cell.state == "reached" else EDITS.get((cell.kind, cell.state), {})
    )
    for path, text in edits.items():
        life.edit(path, text)

    assert_dry_run(life, cell, tmp_path, outcome, readers_impacted)

    before = snapshot(life)
    subject, readers = SUBJECT[cell.kind]
    fail = (lambda action: action.startswith("verify-")) if outcome == CHECKED else None
    step = run(life, cell, tmp_path, fail=fail)

    if outcome == REFUSED:
        message = failed(step)
        assert message is not None and "cannot be updated in place" in message
        assert "rebuild" in message and named(cell) in message
        assert not step.calls, step.calls
        assert snapshot(life) == before
        return
    if outcome == CHECKED:
        # Fabric's check refused the shape: nothing else ran, nothing changed.
        assert failed(step) is not None or not step.result.succeeded
        assert step.calls and all(c.startswith("verify-") for c in step.calls), (
            step.calls
        )
        assert snapshot(life) == before
        return

    message = failed(step)
    assert message is None, message
    assert step.result.succeeded, step.statuses

    if outcome == REBUILT:
        assert_rebuilt(life, before, subject, step)
    elif outcome == REDEFINED:
        node = NODES[subject]
        row = life.registered(node.identity)
        assert row["build_datetime"] != before[subject][0]["build_datetime"]
    elif outcome == IN_PLACE:
        assert_data_kept(life, before, subject)
        node = NODES[subject]
        row = life.registered(node.identity)
        assert row is not None
        if cell.kind == "importer":
            assert row == before[subject][0], "its own document did not change"
        else:
            assert row["signature"] != before[subject][0]["signature"], (
                "the new definition is certified"
            )
        assert f"{node.target}:{node.name}" not in step.dropped
        slug = node.identity.replace("/", "--")
        assert not any(c == f"object-{slug}" for c in step.calls), step.calls
        if node.area == "tables" and cell.kind != "importer":
            assert f"verify-{slug}" in step.calls, step.calls
    elif outcome in (HELD, UNTOUCHED) and subject is not None:
        assert_untouched(life, before, subject)
    elif outcome == UNTOUCHED:
        slug = f"runtime-{SALES}/file-_/Load/lib/h.py".replace("/", "--")
        assert slug not in step.calls, step.calls
    elif outcome == KEPT:
        assert_data_kept(life, before, subject)
    elif outcome == REPOINTED:
        node = NODES[subject]
        assert (
            life.registered(node.identity)["build_datetime"]
            != before[subject][0]["build_datetime"]
        )
    elif outcome == DEPLOYED:
        slug = f"runtime-{SALES}/file-_/Load/lib/h.py".replace("/", "--")
        assert slug in step.calls, step.calls

    for reader in readers:
        if readers_impacted:
            assert_rebuilt(life, before, reader, step)
        else:
            assert_untouched(life, before, reader)
    assert_settled(life)
