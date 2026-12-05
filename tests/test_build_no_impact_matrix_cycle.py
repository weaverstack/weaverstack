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

The states are a change to metadata only, a change to only how a table
compares (``Comparison columns`` or ``Comparison exclusions``, the change a
production Build makes in place), a change of shape, a change of kind (to a
View or to a pointer), impact reaching the object, and nothing at all.

A shape a query infers is known only to the engine, so a Warehouse table's or
a Spark SQL Table's shape change is caught by the in-place check Fabric runs
first. Here that check's refusal is the executor's failure, and the cell
proves what Weaver decides around it: the check is planned, runs before
everything else, and a refusal leaves the whole estate and catalogue as they
were. The hosted lifecycle tests prove the check itself.

After every cell that succeeds, the next ordinary Build plans nothing at all:
no object, procedure or module.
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
#: A second Lakehouse, whose folder a Sales folder can become a pointer to.
STOCK = "Lakehouse/Stock"
TARGETS = {SALES: "Sales_LH", REPORTING: "Reporting_WH", STOCK: "Stock_LH"}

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
    comparison=False,
):
    listed = "".join(f"  - {dep}\n" for dep in deps or ())
    dependencies = f"Dependencies:\n{listed}" if deps else "Dependencies: []\n"
    if deps is None:
        dependencies = ""  # discovered from its imports
    guard = "Prohibit rebuild: true\n" if protected else ""
    excluded = "Comparison exclusions: Amount\n" if comparison else ""
    name = object_id.replace(".", "__")
    return f'''"""
Table ID: {object_id}
Description: {described}
Lineage: A source system.
Primary key: {key}
{excluded}{dependencies}{guard}Schema:
  {key}: string
  Amount: string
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
select {columns} from Sales.Up;
"""


def warehouse_table(*, described="A table.", kind="int", comparison=False):
    compared = "Comparison columns: Amount\n\n" if comparison else ""
    return f"""/*
Table ID: Sales.W

Description: {described}

Lineage: $Sales.P

Primary key: Id

{compared}Dependencies:
  - Sales.P
*/
select cast(Id as {kind}) as Id, cast(Id as int) as Amount from Sales.P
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


def pointer(source="Sales.Up", *, also=()):
    """Reporting's pointers: ``Sales.P``, and ``also`` names more onto Sales.Alt."""

    extra = "".join(
        f"  {REPORTING}/{name}: {SALES}/Tables/Sales.Alt\n" for name in also
    )
    return f"logical:\n  {REPORTING}/Sales.P: {SALES}/Tables/{source}\n{extra}"


def sales_view(object_id, dep="Sales.Up"):
    """A Spark SQL View, as a Table or a View becomes when its kind changes."""

    return f"""/*
View ID: {object_id}

Description: Now a view.

Lineage: ${dep}

Dependencies:
  - {dep}
*/
select Id from {dep}
"""


def sales_pointer(object_id, kind="table"):
    """A Lakehouse shortcut named ``object_id``: a table onto Reporting's
    Sales.W, or a folder onto Stock's Raw.Other."""

    target = f"{STOCK}/Files/Raw.Other" if kind == "folder" else f"{REPORTING}/Sales.W"
    return (
        "from weaver import Shortcut\n\n"
        f"{object_id.replace('.', '__')} = Shortcut(\n"
        f'    shortcut_type="{kind}",\n'
        '    target_type="logical",\n'
        f'    target="{target}",\n'
        ")\n"
    )


def folder(object_id="Raw.F", *, described="A folder.", imports=""):
    name = object_id.replace(".", "__")
    return f'''"""
Folder ID: {object_id}
Description: {described}
Lineage: A source system.
File key: "*.csv"
"""
{imports}from weaver import Folder

class {name}(Folder):
    def read(self):
        return self.staging_folder(), []
'''


def inferred_table(*, described="A table.", extra=False, comparison=False):
    """A Spark SQL Lakehouse Table whose shape its query infers."""

    columns = "Id, Id as Amount, 2 as Extra" if extra else "Id, Id as Amount"
    excluded = "Comparison exclusions: Amount\n\n" if comparison else ""
    return f"""/*
Table ID: Sales.Q

Description: {described}

Lineage: $Sales.Up

Primary key: Id

{excluded}Dependencies:
  - Sales.Up
*/
select {columns} from Sales.Up;
"""


def reporting_view(object_id, dep, *, described="A view.", extra=False):
    columns = "Id, 2 as Extra" if extra else "Id"
    return f"""/*
View ID: {object_id}

Description: {described}

Lineage: ${dep}

Dependencies:
  - {dep}
*/
select {columns} from {dep}
"""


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
    "F": Node(
        f"{SALES}/Files/Raw.F",
        TARGETS[SALES],
        "folders",
        "Raw.F",
        f"{SALES}/Files/Raw__F.py",
    ),
    "FO": Node(
        f"{STOCK}/Files/Raw.Other",
        TARGETS[STOCK],
        "folders",
        "Raw.Other",
        f"{STOCK}/Files/Raw__Other.py",
    ),
    "FR": _sales("FR"),
    "FI": Node(
        f"{SALES}/Files/Raw.FI",
        TARGETS[SALES],
        "folders",
        "Raw.FI",
        f"{SALES}/Files/Raw__FI.py",
    ),
    "FIR": _sales("FIR"),
    "Q": _sales("Q", path="Tables/Sales.Q.sql"),
    "QR": _sales("QR"),
    "WV": _reporting("WV", "views", "Sales.WV.sql", data=False),
    "WVR": _reporting("WVR", "views", "Sales.WVR.sql", data=False),
}
HELPER_PATH = f"{SALES}/lib/h.py"
#: Where a Lakehouse shortcut is written, when a kind change makes one.
SALES_SHORTCUTS = f"{SALES}/shortcuts.py"


def project(**edits) -> dict[str, str]:
    """The project, with ``edits`` naming a node's new text or the helper's."""

    files = {
        f"{SALES}/schemas/Sales.yml": "Schema ID: Sales\nDescription: Sales.\n",
        f"{SALES}/schemas/Raw.yml": "Schema ID: Raw\nDescription: Raw files.\n",
        f"{STOCK}/schemas/Raw.yml": "Schema ID: Raw\nDescription: Raw files.\n",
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
        NODES["F"].path: folder(),
        NODES["FO"].path: folder("Raw.Other"),
        NODES["FR"].path: python_table(
            "Sales.FR", None, imports="from Files.Raw__F import Raw__F\n"
        ),
        NODES["FI"].path: folder("Raw.FI", imports="from lib.h import tidy\n"),
        NODES["FIR"].path: python_table(
            "Sales.FIR", None, imports="from Files.Raw__FI import Raw__FI\n"
        ),
        NODES["Q"].path: inferred_table(),
        NODES["QR"].path: python_table("Sales.QR", ["Sales.Q"]),
        NODES["WV"].path: reporting_view("Sales.WV", "Sales.P"),
        NODES["WVR"].path: reporting_view("Sales.WVR", "Sales.WV"),
    }
    files.update(edits)
    return files


# --- the axes --------------------------------------------------------------------

DIRECTIVES = ("neither", "rebuild", "no_impact", "both")
STATES = (
    "metadata",
    "comparison",
    "shape",
    "to_view",
    "to_pointer",
    "reached",
    "untouched",
)
KINDS = (
    "lakehouse_table",
    "inferred_table",
    "warehouse_table",
    "folder",
    "view",
    "warehouse_view",
    "prohibit_rebuild",
    "pointer",
    "helper",
    "importer",
    "folder_importer",
    "semantic_model",
)
ROUTES = ("flags", "policy", "bundle")

#: The node each kind's cells name, and the readers of it whose fate they assert.
SUBJECT = {
    "lakehouse_table": ("T", ("TR",)),
    "inferred_table": ("Q", ("QR",)),
    "warehouse_table": ("W", ("WR",)),
    "folder": ("F", ("FR",)),
    "view": ("V", ("VR",)),
    "warehouse_view": ("WV", ("WVR",)),
    "prohibit_rebuild": ("G", ("GR",)),
    "pointer": ("P", ("W", "WR")),
    "helper": (None, ("I", "IR", "FI", "FIR")),
    "importer": ("I", ("IR",)),
    "folder_importer": ("FI", ("FIR",)),
}
#: Kinds whose cells change the lib/ helper the subject imports, not the subject.
IMPORTERS = ("importer", "folder_importer")


def _becomes_view(short, *, dep="Sales.Up"):
    """The Lakehouse object ``short`` becomes a Spark SQL View of the same name."""

    node = NODES[short]
    return {
        node.path: None,
        f"{SALES}/Tables/{node.name}.sql": sales_view(node.name, dep),
    }


def _becomes_pointer(short, kind="table"):
    """The Lakehouse object ``short`` becomes a shortcut of the same name."""

    node = NODES[short]
    return {node.path: None, SALES_SHORTCUTS: sales_pointer(node.name, kind)}


#: What each state edits before the Build. ``None`` removes a file.
EDITS = {
    ("lakehouse_table", "metadata"): {
        NODES["T"].path: python_table("Sales.T", ["Sales.Up"], described="Revised.")
    },
    ("lakehouse_table", "comparison"): {
        NODES["T"].path: python_table("Sales.T", ["Sales.Up"], comparison=True)
    },
    ("lakehouse_table", "shape"): {
        NODES["T"].path: python_table("Sales.T", ["Sales.Up"], key="Key")
    },
    ("lakehouse_table", "to_view"): _becomes_view("T"),
    ("lakehouse_table", "to_pointer"): _becomes_pointer("T"),
    ("inferred_table", "metadata"): {
        NODES["Q"].path: inferred_table(described="Revised.")
    },
    ("inferred_table", "comparison"): {
        NODES["Q"].path: inferred_table(comparison=True)
    },
    ("inferred_table", "shape"): {NODES["Q"].path: inferred_table(extra=True)},
    ("inferred_table", "to_view"): {NODES["Q"].path: sales_view("Sales.Q")},
    ("inferred_table", "to_pointer"): _becomes_pointer("Q"),
    ("warehouse_table", "metadata"): {
        NODES["W"].path: warehouse_table(described="Revised.")
    },
    ("warehouse_table", "comparison"): {
        NODES["W"].path: warehouse_table(comparison=True)
    },
    ("warehouse_table", "shape"): {NODES["W"].path: warehouse_table(kind="bigint")},
    ("warehouse_table", "to_view"): {
        NODES["W"].path: reporting_view("Sales.W", "Sales.P")
    },
    ("warehouse_table", "to_pointer"): {
        NODES["W"].path: None,
        NODES["P"].path: pointer(also=("Sales.W",)),
    },
    ("folder", "metadata"): {NODES["F"].path: folder(described="Revised.")},
    ("folder", "to_pointer"): _becomes_pointer("F", "folder"),
    ("view", "metadata"): {NODES["V"].path: spark_view(described="Revised.")},
    ("view", "shape"): {NODES["V"].path: spark_view(extra=True)},
    ("view", "to_pointer"): _becomes_pointer("V"),
    ("warehouse_view", "metadata"): {
        NODES["WV"].path: reporting_view("Sales.WV", "Sales.P", described="Revised.")
    },
    ("warehouse_view", "shape"): {
        NODES["WV"].path: reporting_view("Sales.WV", "Sales.P", extra=True)
    },
    ("warehouse_view", "to_pointer"): {
        NODES["WV"].path: None,
        NODES["P"].path: pointer(also=("Sales.WV",)),
    },
    ("prohibit_rebuild", "metadata"): {
        NODES["G"].path: python_table(
            "Sales.G", ["Sales.Up"], protected=True, described="Revised."
        )
    },
    ("prohibit_rebuild", "comparison"): {
        NODES["G"].path: python_table(
            "Sales.G", ["Sales.Up"], protected=True, comparison=True
        )
    },
    ("prohibit_rebuild", "shape"): {
        NODES["G"].path: python_table(
            "Sales.G", ["Sales.Up"], protected=True, key="Key"
        )
    },
    ("prohibit_rebuild", "to_view"): _becomes_view("G"),
    ("prohibit_rebuild", "to_pointer"): _becomes_pointer("G"),
    ("pointer", "metadata"): {NODES["P"].path: pointer("Sales.Alt")},
    ("pointer", "to_view"): {
        NODES[
            "P"
        ].path: f"logical:\n  {REPORTING}/Sales.PA: {SALES}/Tables/Sales.Alt\n",
        f"{REPORTING}/Sales.P.sql": reporting_view("Sales.P", "Sales.PA"),
    },
    ("helper", "metadata"): {HELPER_PATH: HELPER + "# revised\n"},
    ("importer", "metadata"): {HELPER_PATH: HELPER + "# revised\n"},
    ("folder_importer", "metadata"): {HELPER_PATH: HELPER + "# revised\n"},
}
REACHED = {NODES["Up"].path: python_table("Sales.Up", described="Revised.")}

# Outcomes for the object itself.
REBUILT = "dropped and rebuilt"
REPLACED = "dropped and replaced by its new kind"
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


def row(neither, rebuild, no_impact, both):
    """One (kind, state)'s four directives, each (outcome, readers impacted)."""

    return dict(zip(DIRECTIVES, (neither, rebuild, no_impact, both)))


#: A data-holding object's kind change: refused under no_impact alone.
KIND_CHANGE = row((REPLACED, R), (REPLACED, R), (REFUSED, N), (REPLACED, N))
#: A data-holding object's own change, as no_impact alone keeps its data.
KEEPS_DATA = row((REBUILT, R), (REBUILT, R), (IN_PLACE, N), (REBUILT, N))
#: A change no plan can see, which Fabric's in-place shape check refuses.
CHECKED_IN_FABRIC = row((REBUILT, R), (REBUILT, R), (CHECKED, N), (REBUILT, N))
#: A change the plan refuses from the catalogue: the primary key.
REFUSED_BY_PLAN = row((REBUILT, R), (REBUILT, R), (REFUSED, N), (REBUILT, N))
#: Impact from upstream reaches the object.
REACHED_ROW = row((REBUILT, R), (REBUILT, R), (HELD, N), (REBUILT, N))
#: Nothing changed: only rebuild does anything.
UNTOUCHED_ROW = row((UNTOUCHED, N), (REBUILT, R), (UNTOUCHED, N), (REBUILT, N))
#: A View's own change: it holds no data, so it is redefined.
VIEW_CHANGE = row((REBUILT, R), (REBUILT, R), (REDEFINED, N), (REBUILT, N))

#: (kind, state) -> {directive: (what happens to it, are its readers impacted)}
EXPECTED = {
    ("lakehouse_table", "metadata"): KEEPS_DATA,
    ("lakehouse_table", "comparison"): KEEPS_DATA,
    ("lakehouse_table", "shape"): REFUSED_BY_PLAN,
    ("lakehouse_table", "to_view"): KIND_CHANGE,
    ("lakehouse_table", "to_pointer"): KIND_CHANGE,
    ("lakehouse_table", "reached"): REACHED_ROW,
    ("lakehouse_table", "untouched"): UNTOUCHED_ROW,
    ("inferred_table", "metadata"): KEEPS_DATA,
    ("inferred_table", "comparison"): KEEPS_DATA,
    ("inferred_table", "shape"): CHECKED_IN_FABRIC,
    ("inferred_table", "to_view"): KIND_CHANGE,
    ("inferred_table", "to_pointer"): KIND_CHANGE,
    ("inferred_table", "reached"): REACHED_ROW,
    ("inferred_table", "untouched"): UNTOUCHED_ROW,
    ("warehouse_table", "metadata"): KEEPS_DATA,
    ("warehouse_table", "comparison"): KEEPS_DATA,
    ("warehouse_table", "shape"): CHECKED_IN_FABRIC,
    ("warehouse_table", "to_view"): KIND_CHANGE,
    ("warehouse_table", "to_pointer"): KIND_CHANGE,
    ("warehouse_table", "reached"): REACHED_ROW,
    ("warehouse_table", "untouched"): UNTOUCHED_ROW,
    ("folder", "metadata"): KEEPS_DATA,
    ("folder", "to_pointer"): KIND_CHANGE,
    ("folder", "untouched"): UNTOUCHED_ROW,
    ("view", "metadata"): VIEW_CHANGE,
    ("view", "shape"): VIEW_CHANGE,
    ("view", "to_pointer"): KIND_CHANGE,
    ("view", "reached"): REACHED_ROW,
    ("view", "untouched"): UNTOUCHED_ROW,
    ("warehouse_view", "metadata"): VIEW_CHANGE,
    ("warehouse_view", "shape"): VIEW_CHANGE,
    ("warehouse_view", "to_pointer"): KIND_CHANGE,
    ("warehouse_view", "reached"): REACHED_ROW,
    ("warehouse_view", "untouched"): UNTOUCHED_ROW,
    ("prohibit_rebuild", "metadata"): row(
        (KEPT, N), (REBUILT, R), (IN_PLACE, N), (REBUILT, N)
    ),
    ("prohibit_rebuild", "comparison"): row(
        (KEPT, N), (REBUILT, R), (IN_PLACE, N), (REBUILT, N)
    ),
    ("prohibit_rebuild", "shape"): row(
        (KEPT, N), (REBUILT, R), (REFUSED, N), (REBUILT, N)
    ),
    ("prohibit_rebuild", "to_view"): KIND_CHANGE,
    ("prohibit_rebuild", "to_pointer"): KIND_CHANGE,
    ("prohibit_rebuild", "reached"): row(
        (KEPT, N), (REBUILT, R), (HELD, N), (REBUILT, N)
    ),
    ("prohibit_rebuild", "untouched"): UNTOUCHED_ROW,
    ("pointer", "metadata"): row(
        (REPOINTED, R), (REPOINTED, R), (REPOINTED, N), (REPOINTED, N)
    ),
    ("pointer", "to_view"): row(
        (REPLACED, R), (REPLACED, R), (REPLACED, N), (REPLACED, N)
    ),
    ("pointer", "reached"): row(
        (REPOINTED, R), (REPOINTED, R), (REPOINTED, N), (REPOINTED, N)
    ),
    ("pointer", "untouched"): row(
        (UNTOUCHED, N), (REPOINTED, R), (UNTOUCHED, N), (REPOINTED, N)
    ),
    ("helper", "metadata"): row(
        (DEPLOYED, R), (DEPLOYED, R), (DEPLOYED, N), (DEPLOYED, N)
    ),
    ("helper", "untouched"): row(
        (UNTOUCHED, N), (DEPLOYED, R), (UNTOUCHED, N), (DEPLOYED, N)
    ),
    ("importer", "metadata"): KEEPS_DATA,
    ("importer", "reached"): REACHED_ROW,
    ("importer", "untouched"): UNTOUCHED_ROW,
    ("folder_importer", "metadata"): KEEPS_DATA,
    ("folder_importer", "untouched"): UNTOUCHED_ROW,
}

#: Cells that cannot occur, and why.
_NO_ROWS = "it holds no rows of its own, so it has no comparison columns"
NOT_APPLICABLE = {
    ("folder", "comparison"): (
        "a Folder keeps files, not rows, so it has no comparison columns"
    ),
    ("folder", "shape"): (
        "a Folder has no physical shape to change: its files are kept as they are"
    ),
    ("folder", "to_view"): "a Folder lives in Files, where no View can stand",
    ("folder", "reached"): (
        "a Folder reads no managed object, so no impact can reach it"
    ),
    ("view", "comparison"): f"a View is never loaded: {_NO_ROWS}",
    ("view", "to_view"): "it is already a View",
    ("warehouse_view", "comparison"): f"a View is never loaded: {_NO_ROWS}",
    ("warehouse_view", "to_view"): "it is already a View",
    ("pointer", "comparison"): f"a pointer is never loaded: {_NO_ROWS}",
    ("pointer", "shape"): (
        "a pointer has no shape of its own: it presents its source's, so its "
        "only change is where it points (the metadata row)"
    ),
    ("pointer", "to_pointer"): "it is already a pointer",
    ("helper", "comparison"): "a lib/ helper is Python code with no rows",
    ("helper", "shape"): "a lib/ helper is Python code with no physical shape",
    ("helper", "to_view"): "a lib/ helper is Python code, never a View",
    ("helper", "to_pointer"): "a lib/ helper is Python code, never a pointer",
    ("helper", "reached"): (
        "a lib/ helper is no graph node, so no impact reaches it; it changes "
        "only when its own bytes do"
    ),
    **{
        ("importer", state): (
            "an importer's own document change is the lakehouse_table row; here "
            "the change is the helper it runs"
        )
        for state in ("comparison", "shape", "to_view", "to_pointer")
    },
    **{
        ("folder_importer", state): (
            "a Folder's own document change is the folder row; here the change "
            "is the lib/ helper it imports"
        )
        for state in ("comparison", "shape", "to_view", "to_pointer")
    },
    ("folder_importer", "reached"): (
        "a Folder reads no managed object, so no impact can reach it"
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
    """Build the cell through its route; the step that changed the estate.

    Only ``rebuild`` can need confirmation, so the command line says ``--yes``
    for it alone: any other cell that asked would be refused.
    """

    if cell.route == "flags":
        granted = ["--yes"] if cell.directive in ("rebuild", "both") else []
        return life.build(cli=[*flags(cell), "--non-interactive", *granted], fail=fail)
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
    installed = life.install(bundle, fail=fail)
    installed.asked = written.asked + installed.asked
    return installed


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
    if outcome in (REBUILT, REPLACED, REPOINTED):
        if cell.state == "reached" and cell.directive == "no_impact":
            return cut
        if cell.directive in ("rebuild", "both"):
            reason = rebuild
        elif cell.state == "reached":
            return "impact from"
        elif cell.kind in IMPORTERS:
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


def assert_refusal(message: str | None, cell: Cell) -> None:
    assert message is not None and "cannot be updated in place" in message
    assert "rebuild" in message and named(cell) in message
    if cell.state in ("to_view", "to_pointer"):
        assert "would become a" in message, message


def assert_dry_run(life, cell, tmp_path, outcome, readers_impacted):
    preview = life.build(dry_run=True, **options(cell, tmp_path))
    subject, readers = SUBJECT[cell.kind]
    if outcome == REFUSED:
        assert_refusal(failed(preview), cell)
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
        if outcome == REPLACED and NODES[subject].data:
            assert any(e["consequence"] == "dropped_data" for e in own), own
        if outcome == UNTOUCHED:
            assert not own, own
    if cell.kind == "helper" and outcome == DEPLOYED and not readers_impacted:
        for short in ("I", "FI"):
            importer = [e for e in mapped if e["name"] == NODES[short].name]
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


def assert_replaced(life, before, short, step):
    """Its data is dropped, and it is certified again as its new kind."""

    node = NODES[short]
    row, _status, _content = before[short]
    now = life.registered(node.identity)
    assert now is not None, f"{short} is no longer certified"
    assert now["build_datetime"] != row["build_datetime"], f"{short} was not replaced"
    assert now["object_type"] != row["object_type"] or now.get(
        "object_role"
    ) != row.get("object_role"), (row, now)
    if node.data:
        assert f"{node.target}:{node.name}" in step.dropped, step.dropped
        assert life.content(node.target, node.area, node.name) != "loaded", short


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


def runtime_actions(step, short) -> list[str]:
    """The procedure or module actions deployed for one object."""

    name = NODES[short].name
    spelled = (name, name.replace(".", "__"))
    return [
        call
        for call in step.calls
        if call.startswith("runtime-") and any(s in call for s in spelled)
    ]


def assert_settled(life):
    """The next ordinary Build plans nothing: no object, procedure or module."""

    step = life.build(dry_run=True)
    assert step.error is None, step.error
    assert not step.selection.selected_for_build, step.selection.selected_for_build
    assert not step.selection.selected_for_drop, step.selection.selected_for_drop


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
        assert_refusal(failed(step), cell)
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
    if cell.directive in ("neither", "no_impact"):
        assert not step.asked, step.asked

    if outcome == REBUILT:
        assert_rebuilt(life, before, subject, step)
    elif outcome == REPLACED:
        assert_replaced(life, before, subject, step)
    elif outcome == REDEFINED:
        node = NODES[subject]
        row = life.registered(node.identity)
        assert row["build_datetime"] != before[subject][0]["build_datetime"]
    elif outcome == IN_PLACE:
        assert_data_kept(life, before, subject)
        node = NODES[subject]
        row = life.registered(node.identity)
        assert row is not None
        if cell.kind in IMPORTERS:
            assert row == before[subject][0], "its own document did not change"
        else:
            assert row["signature"] != before[subject][0]["signature"], (
                "the new definition is certified"
            )
            # Nothing was built, so its build datetime stays.
            assert row["build_datetime"] == before[subject][0]["build_datetime"]
        assert f"{node.target}:{node.name}" not in step.dropped
        slug = node.identity.replace("/", "--")
        assert not any(c == f"object-{slug}" for c in step.calls), step.calls
        if node.area == "tables" and cell.kind not in IMPORTERS:
            assert f"verify-{slug}" in step.calls, step.calls
        if cell.state == "comparison":
            # The production change: the procedure or module that compares.
            assert runtime_actions(step, subject), step.calls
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


# --- what waits on the in-place checks -------------------------------------------


def _two_in_place(life):
    """Sales.T and Sales.W each change only how they compare, both in place."""

    life.edit(*next(iter(EDITS[("lakehouse_table", "comparison")].items())))
    life.edit(*next(iter(EDITS[("warehouse_table", "comparison")].items())))
    return {"no_impact": [NODES["T"].name, NODES["W"].name]}


@weaver_test()
@pytest.mark.parametrize("refused", ["T", "W"])
def test_one_refused_check_stops_every_other_action(life, refused):
    """Each Table's procedure or module waits for every check, not its own."""

    directives = _two_in_place(life)
    before = snapshot(life)
    slug = NODES[refused].identity.replace("/", "--")
    step = life.build(fail=lambda action: action == f"verify-{slug}", **directives)
    assert not step.result.succeeded
    # Only the checks themselves ran; neither procedure nor module deployed.
    assert step.calls and all(c.startswith("verify-") for c in step.calls), step.calls
    assert snapshot(life) == before


def _ancestors(actions, action_id) -> set[str]:
    found, pending = set(), [action_id]
    while pending:
        for edge in actions[pending.pop()].depends_on:
            if edge not in found:
                found.add(edge)
                pending.append(edge)
    return found


@weaver_test()
def test_every_action_waits_for_every_check_and_decertification(life):
    step = life.build(dry_run=True, **_two_in_place(life))
    assert step.error is None, step.error
    actions = {
        action.id: action
        for sequence in step.plan.sequences
        for batch in sequence.batches
        for action in batch.actions
    }
    checks = {a for a in actions if a.startswith("verify-")}
    assert len(checks) == 2, sorted(actions)
    assert "catalogue-before-build" in actions
    runtime = [a for a in actions if a.startswith("runtime-")]
    assert len(runtime) >= 2, sorted(actions)
    for action_id in actions:
        if action_id in checks:
            assert not actions[action_id].depends_on
            continue
        waits = _ancestors(actions, action_id)
        assert checks <= waits, (action_id, sorted(waits))
        if action_id != "catalogue-before-build":
            assert "catalogue-before-build" in waits, (action_id, sorted(waits))


@weaver_test()
def test_a_plan_that_would_drop_no_impact_data_fails_before_any_work(life, monkeypatch):
    """The planner's own invariant: if selection ever let a no_impact object
    through to a drop, the Build refuses before anything runs."""

    import weaver.build_bundle.incremental as incremental

    life.edit(*next(iter(EDITS[("lakehouse_table", "metadata")].items())))
    monkeypatch.setattr(incremental, "updated_in_place", lambda *a, **k: (set(), set()))
    before = snapshot(life)
    step = life.build(no_impact=[NODES["T"].name])
    assert step.error is not None
    assert "defect in Weaver" in str(step.error), step.error
    assert NODES["T"].identity in str(step.error)
    assert not step.calls, step.calls
    assert snapshot(life) == before


@weaver_test()
@pytest.mark.parametrize("kept", [True, False], ids=["with-no-impact", "without"])
def test_after_a_failed_in_place_build_only_a_rerun_with_no_impact_keeps_data(
    life, kept
):
    """Keep the no_impact instruction until a Build with it has succeeded.

    The Build fails after the module deploys and before the Registry is
    published, so the catalogue still holds the old definition. A rerun with
    the instruction updates the Table in place again; one without it sees an
    ordinary changed Table, which is dropped and rebuilt with its readers.
    """

    life.edit(*next(iter(EDITS[("lakehouse_table", "comparison")].items())))
    directives = {"no_impact": [NODES["T"].name]}
    before = snapshot(life)
    failed_step = life.build(
        fail=lambda action: action == "publish-catalogue", **directives
    )
    assert not failed_step.result.succeeded
    assert runtime_actions(failed_step, "T"), failed_step.calls
    assert "publish-registry" not in failed_step.calls, failed_step.calls
    assert_data_kept(life, before, "T")

    given = directives if kept else {}
    preview = life.build(dry_run=True, **given)
    assert preview.error is None, preview.error
    dropped = {
        e["name"] for e in effects(preview) if e["consequence"] == "dropped_data"
    }
    if kept:
        assert not dropped & {NODES["T"].name, NODES["TR"].name}, dropped
    else:
        assert {NODES["T"].name, NODES["TR"].name} <= dropped, dropped

    step = life.build(answer=True, **given)
    assert step.error is None and step.result.succeeded, step.statuses
    if kept:
        assert_data_kept(life, before, "T")
        assert_untouched(life, before, "TR")
    else:
        assert_rebuilt(life, before, "T", step)
        assert_rebuilt(life, before, "TR", step)
    assert_settled(life)


# --- what the Build and the command line say -----------------------------------------


@weaver_test()
def test_the_install_selection_counts_what_is_updated_and_redefined_in_place(
    life, tmp_path
):
    directives = _two_in_place(life)
    life.edit(*next(iter(EDITS[("view", "metadata")].items())))
    directives["no_impact"].append(NODES["V"].name)
    step = life.build(**directives)
    assert step.error is None and step.result.succeeded, step.statuses
    lines = [" ".join(line.split()) for line in step.reported]
    # Sales holds T in place and redefines V; Reporting holds W in place.
    assert lines.count("updated in place 1") == 2, step.reported
    assert lines.count("redefined in place 1") == 1, step.reported

    life.edit(*next(iter(EDITS[("lakehouse_table", "metadata")].items())))
    life.edit(NODES["V"].path, spark_view(described="Revised again."))
    shown = life.build(
        cli=[
            "--bundle-only",
            f"--bundle-path={tmp_path / 'bundle'}",
            "--no-impact",
            NODES["T"].name,
            "--no-impact",
            NODES["V"].name,
        ]
    )
    assert shown.cli["code"] == 0, shown.cli
    printed = [" ".join(line.split()) for line in shown.cli["stdout"].splitlines()]
    assert "updated in place 1" in printed, printed
    assert "redefined in place 1" in printed, printed


@weaver_test()
def test_the_command_line_help_states_the_four_rows():
    """``--no-impact`` and ``--build-policy`` say what each directive does."""

    import importlib

    parser = importlib.import_module("weaver_cli.main").build_parser()
    build = next(
        action
        for action in parser._subparsers._group_actions[0].choices.values()
        if action.prog.endswith(" build")
    )
    helps = {
        option: " ".join(action.help.split())
        for action in build._actions
        for option in action.option_strings
    }
    no_impact = helps["--no-impact"]
    for said_ in (
        "Neither: rebuilt if changed, full impact.",
        "--rebuild: dropped and rebuilt, full impact.",
        "--no-impact: updated in place, data kept, no impact.",
        "Both: dropped and rebuilt, no impact.",
        "A change to its physical shape or its kind is refused before any work",
        "A View is redefined in place.",
    ):
        assert said_ in no_impact, (said_, no_impact)
    policy = helps["--build-policy"]
    assert "no_impact alone updates a changed object in place" in policy, policy
    assert "rebuild drops and rebuilds" in policy, policy
    for text in (no_impact, policy):
        assert "until a Build with it has succeeded" in text, text
        assert "rerunning with it is safe" in text, text
