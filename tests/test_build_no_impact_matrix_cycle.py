"""Every directive, object state, kind and route a Build can be given.

The model, of which ``test_build_directive_spec_primitive.py`` proves each table cell as
a pure decision:

1. ``rebuild``: a candidate for normal treatment, as if its signature had
   changed. This overrides Prohibit rebuild.
2. ``no_impact``: taken out of the change, as if its signature had not
   changed, but its metadata, procedure and module still go; refused if the
   declared, Registry and physical types differ (for a mirror, declared and
   Registry only).
3. Both: ``rebuild`` decides the object itself, and its readers are not
   impacted.

Each cell's test id starts with the rule of the specification it proves:
``rule1`` the four directives, ``rule2`` Prohibit rebuild, ``rule3`` what
``no_impact`` alone keeps and ``rule4`` what it refuses.

:data:`EXPECTED` says what each cell does to the object and to its readers,
derived from the specification's tables in
``test_build_directive_spec_primitive.py``, which are written out once. A
cell that cannot occur names why in :data:`NOT_APPLICABLE`, and is kept in
the table so a missing cell is visible. Each cell runs once per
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

Whether no_impact alone may touch an object at all is one decision over the
kind its document declares, the kind its Registry row records and the kind
that is installed (:func:`weaver.build_bundle.in_place.eligibility`). Every
change of kind, for any kinds, is refused. :data:`DECISIONS` writes out each
Registry state by hand (the row matches, is missing while the object is
installed, contradicts the document, contradicts what is installed), and is
tested as a pure function. One lifecycle cell per Registry state and route
proves the refusal end to end under a broad ``.*`` pattern, and one proves
that a brand-new object, which never reaches the decision, is built as ever.
"""

from __future__ import annotations

import copy
import itertools
import json
from dataclasses import dataclass

import pytest
import test_build_directive_spec_primitive as spec
from support.build_lifecycle import Lifecycle, is_sentinel
from support.weaver_test import weaver_test

from weaver.build_bundle import in_place as eligible
from weaver.build_bundle import incremental

SALES = "Lakehouse/Sales"
REPORTING = "Warehouse/Reporting"
#: A second Lakehouse, whose folder a Sales folder can become a pointer to.
STOCK = "Lakehouse/Stock"
TARGETS = {SALES: "Sales_LH", REPORTING: "Reporting_WH", STOCK: "Stock_LH"}

HELPER = "def tidy(value):\n    return value\n"
IMPORT_H = "from lib.h import tidy\n"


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


def folder(object_id="Raw.F", *, described="A folder.", imports="", protected=False):
    name = object_id.replace(".", "__")
    guard = "Prohibit rebuild: true\n" if protected else ""
    return f'''"""
Folder ID: {object_id}
Description: {described}
Lineage: A source system.
File key: "*.csv"
{guard}"""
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
        NODES["FI"].path: folder("Raw.FI", imports=IMPORT_H),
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
HELD = "held"
KEPT = "kept by Prohibit rebuild"
UNTOUCHED = "untouched"
REFUSED = "refused before any work"
CHECKED = "refused by the in-place shape check, before any work"
REPOINTED = "repointed or refreshed in place"
DEPLOYED = "deployed"

R, N = True, False  # readers impacted, or not

#: How the estate shows each of the specification's outcomes.
SHOWN = {
    incremental.REBUILT: REBUILT,
    incremental.IN_PLACE: IN_PLACE,
    incremental.HELD: HELD,
    incremental.KEPT: KEPT,
}


def row(table, *, shown=(), **instead):
    """One (kind, state)'s four directives, each (outcome, readers impacted).

    ``table`` is a table of the specification, by its directive names.
    ``shown`` says how this kind shows one of its outcomes, and ``instead``
    gives a directive's whole outcome where the table has no row for it: a
    Rule 4 refusal, or an unchanged object.
    """

    said = {**SHOWN, **dict(shown)}
    return {
        directive: instead.get(directive)
        or (said[table[named].itself], table[named].readers)
        for directive, named in zip(DIRECTIVES, spec.DIRECTIVES)
    }


def _rule_2(state):
    return {named: spec.RULE_2[(state, named)] for named in spec.DIRECTIVES}


#: Nothing changed: only rebuild does anything.
_UNCHANGED = dict(neither=(UNTOUCHED, N), no_impact=(UNTOUCHED, N))
#: A change of kind, for any kinds: refused under no_impact alone, because the
#: Registry's row records another kind than the document declares.
KIND_CHANGE = row(
    spec.RULE_1, shown={incremental.REBUILT: REPLACED}, no_impact=(REFUSED, N)
)
#: A data-holding object's own change, as no_impact alone keeps its data.
KEEPS_DATA = row(spec.RULE_1)
#: A change no plan can see, which Fabric's in-place shape check refuses.
CHECKED_IN_FABRIC = row(spec.RULE_1, no_impact=(CHECKED, N))
#: A change the plan refuses from the catalogue: the primary key.
REFUSED_BY_PLAN = row(spec.RULE_1, no_impact=(REFUSED, N))
#: Impact from upstream reaches the object.
REACHED_ROW = row(spec.REACHED)
UNTOUCHED_ROW = row(spec.RULE_1, **_UNCHANGED)
#: A View's own change: it holds no data, so the ordinary rules redefine it.
VIEW_CHANGE = row(spec.RULE_1, shown={incremental.IN_PLACE: REBUILT})
#: A pointer holds no data: it is repointed, or refreshed over its own address
#: where a cut holds it.
_POINTER = {
    incremental.REBUILT: REPOINTED,
    incremental.IN_PLACE: REPOINTED,
    incremental.HELD: REPOINTED,
}
#: A lib/ helper is deployed whenever it changes or is named.
_HELPER = {incremental.REBUILT: DEPLOYED, incremental.IN_PLACE: DEPLOYED}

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
    # Kept, but its own change reaches its readers: they read a new definition.
    ("prohibit_rebuild", "metadata"): row(_rule_2("changed")),
    ("prohibit_rebuild", "comparison"): row(_rule_2("changed")),
    ("prohibit_rebuild", "shape"): row(_rule_2("changed"), no_impact=(REFUSED, N)),
    ("prohibit_rebuild", "to_view"): KIND_CHANGE,
    ("prohibit_rebuild", "to_pointer"): KIND_CHANGE,
    ("prohibit_rebuild", "reached"): row(_rule_2("is only reached")),
    ("prohibit_rebuild", "untouched"): UNTOUCHED_ROW,
    ("pointer", "metadata"): row(spec.RULE_1, shown=_POINTER),
    # A pointer holds no data, but a change of kind is never metadata only.
    ("pointer", "to_view"): KIND_CHANGE,
    ("pointer", "reached"): row(spec.REACHED, shown=_POINTER),
    ("pointer", "untouched"): row(spec.RULE_1, shown=_POINTER, **_UNCHANGED),
    ("helper", "metadata"): row(spec.RULE_1, shown=_HELPER),
    ("helper", "untouched"): row(spec.RULE_1, shown=_HELPER, **_UNCHANGED),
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
    def rule(self) -> str:
        """The rule of the specification this cell proves.

        Rule 1 is the four directives; Rule 2 Prohibit rebuild; Rule 3 what
        no_impact alone keeps; Rule 4 what it refuses.
        """

        if self.directive == "no_impact" and self.state in (
            "shape",
            "to_view",
            "to_pointer",
        ):
            return "rule4"
        if self.kind == "prohibit_rebuild":
            return "rule2"
        if self.directive == "no_impact" and self.state not in ("reached", "untouched"):
            return "rule3"
        return "rule1"

    @property
    def id(self) -> str:
        return f"{self.rule}-{self.kind}-{self.state}-{self.directive}-{self.route}"


CELLS = sorted(
    (Cell(*axes) for axes in itertools.product(KINDS, STATES, DIRECTIVES, ROUTES)),
    key=lambda cell: cell.rule,
)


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
        if cell.directive in ("both", "no_impact"):
            return f"{reason}; impact stops here by {cut}"
        return reason
    return None


def effects(step) -> list[dict]:
    return [effect.to_mapping() for effect in step.result.preview.effects]


def said(effect: dict) -> str:
    """What a dry-run line says about why: its reason and its detail."""

    return " ".join(filter(None, (effect.get("reason"), effect.get("detail"))))


MISMATCH = "registry type and declared type mismatch, cannot use no-impact"


def assert_refusal(message: str | None, cell: Cell) -> None:
    assert message is not None, message
    assert "rebuild" in message and named(cell) in message, message
    if cell.state in ("to_view", "to_pointer"):
        # Every change of kind, whatever the kinds, is the Registry's refusal.
        assert MISMATCH in message, message
        assert "the Registry records a" in message, message
        assert "name it in both rebuild and no_impact" in message, message
    else:
        assert "cannot be updated in place" in message, message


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
    elif (
        cell.kind == "prohibit_rebuild"
        and cell.route != "flags"
        and cell.state not in ("to_view", "to_pointer")
    ):
        # Rules 1 and 2: rebuild drops a Prohibit rebuild object after asking.
        # (Its new document, a View or pointer, no longer declares it.)
        assert step.asked, step.asked

    if outcome == REBUILT:
        assert_rebuilt(life, before, subject, step)
    elif outcome == REPLACED:
        assert_replaced(life, before, subject, step)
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


# --- the Registry decides: eligibility as a pure decision --------------------------
#
# Whether no_impact alone may touch an object is one decision over three
# readings of its kind: what the document declares, what its Registry row
# records and what is installed. The table below writes each Registry state
# out by hand; the lifecycle cells after it prove one representative of each
# refusal and of a new object end to end, per route.
#
# Before selection, a Build withdraws every Registry row the inventory
# disproves (``reconcile_catalogue_state``): a row recording a Table where a
# View stands, or where nothing does, is gone by the time eligibility reads
# it. So a drift of type reaches the decision as a missing row (refused) or,
# with nothing installed, as a new object (built). The drift that reaches it
# is of role: a row saying Weaver owns what the inventory lists as a shortcut.

TABLE = eligible.Kind("table", "data")
VIEW = eligible.Kind("view", "data")
FOLDER = eligible.Kind("folder", "data")
LAKE_POINTER = eligible.Kind("table", "shortcut")
HOUSE_POINTER = eligible.Kind("view", "shortcut")
FOLDER_POINTER = eligible.Kind("folder", "shortcut")
#: What an inventory can see: a kind, and a role only for a listed shortcut.
AS_TABLE = eligible.Kind("table")
AS_VIEW = eligible.Kind("view")
AS_FOLDER = eligible.Kind("folder")
AS_LAKE_SHORTCUT = eligible.Kind("table", "shortcut")
AS_FOLDER_SHORTCUT = eligible.Kind("folder", "shortcut")

#: (Registry state, what it is): (declared, Registry, installed, decision).
DECISIONS = {
    # The row matches the document and what is installed.
    ("matches", "Table"): (TABLE, TABLE, AS_TABLE, incremental.IN_PLACE),
    ("matches", "Folder"): (FOLDER, FOLDER, AS_FOLDER, incremental.IN_PLACE),
    ("matches", "View"): (VIEW, VIEW, AS_VIEW, incremental.REBUILT),
    ("matches", "Lakehouse pointer"): (
        LAKE_POINTER,
        LAKE_POINTER,
        AS_LAKE_SHORTCUT,
        incremental.REBUILT,
    ),
    ("matches", "Lakehouse pointer the inventory does not list"): (
        LAKE_POINTER,
        LAKE_POINTER,
        AS_TABLE,
        incremental.REBUILT,
    ),
    ("matches", "Warehouse pointer"): (
        HOUSE_POINTER,
        HOUSE_POINTER,
        AS_VIEW,
        incremental.REBUILT,
    ),
    ("matches", "Folder pointer"): (
        FOLDER_POINTER,
        FOLDER_POINTER,
        AS_FOLDER_SHORTCUT,
        incremental.REBUILT,
    ),
    # Installed, but no Registry row.
    ("row missing", "Table"): (TABLE, None, AS_TABLE, eligible.MISSING_ROW),
    ("row missing", "Folder"): (FOLDER, None, AS_FOLDER, eligible.MISSING_ROW),
    ("row missing", "View"): (VIEW, None, AS_VIEW, eligible.MISSING_ROW),
    ("row missing", "pointer"): (
        LAKE_POINTER,
        None,
        AS_LAKE_SHORTCUT,
        eligible.MISSING_ROW,
    ),
    ("row missing", "Table installed as a View"): (
        TABLE,
        None,
        AS_VIEW,
        eligible.MISSING_ROW,
    ),
    # The row contradicts the document: every change of kind.
    ("contradicts declared", "Table to View"): (
        VIEW,
        TABLE,
        AS_TABLE,
        eligible.KIND_CHANGE,
    ),
    ("contradicts declared", "View to Table"): (
        TABLE,
        VIEW,
        AS_VIEW,
        eligible.KIND_CHANGE,
    ),
    ("contradicts declared", "Table to Lakehouse pointer"): (
        LAKE_POINTER,
        TABLE,
        AS_TABLE,
        eligible.KIND_CHANGE,
    ),
    ("contradicts declared", "Table to Warehouse pointer"): (
        HOUSE_POINTER,
        TABLE,
        AS_TABLE,
        eligible.KIND_CHANGE,
    ),
    ("contradicts declared", "Lakehouse pointer to Table"): (
        TABLE,
        LAKE_POINTER,
        AS_LAKE_SHORTCUT,
        eligible.KIND_CHANGE,
    ),
    ("contradicts declared", "Warehouse pointer to View"): (
        VIEW,
        HOUSE_POINTER,
        AS_VIEW,
        eligible.KIND_CHANGE,
    ),
    ("contradicts declared", "View to Warehouse pointer"): (
        HOUSE_POINTER,
        VIEW,
        AS_VIEW,
        eligible.KIND_CHANGE,
    ),
    ("contradicts declared", "Folder to Folder pointer"): (
        FOLDER_POINTER,
        FOLDER,
        AS_FOLDER,
        eligible.KIND_CHANGE,
    ),
    ("contradicts declared", "Folder pointer to Folder"): (
        FOLDER,
        FOLDER_POINTER,
        AS_FOLDER_SHORTCUT,
        eligible.KIND_CHANGE,
    ),
    ("contradicts declared", "Folder to Table"): (
        TABLE,
        FOLDER,
        AS_FOLDER,
        eligible.KIND_CHANGE,
    ),
    ("contradicts declared", "document removed"): (
        None,
        TABLE,
        AS_TABLE,
        eligible.KIND_CHANGE,
    ),
    ("contradicts declared", "a row tampered to View"): (
        TABLE,
        VIEW,
        AS_TABLE,
        eligible.KIND_CHANGE,
    ),
    # The row matches the document but not what is installed: drift.
    ("contradicts installed", "Table installed as a View"): (
        TABLE,
        TABLE,
        AS_VIEW,
        eligible.DRIFT,
    ),
    ("contradicts installed", "View installed as a Table"): (
        VIEW,
        VIEW,
        AS_TABLE,
        eligible.DRIFT,
    ),
    ("contradicts installed", "Table installed as a shortcut"): (
        TABLE,
        TABLE,
        AS_LAKE_SHORTCUT,
        eligible.DRIFT,
    ),
    ("contradicts installed", "Folder installed as a shortcut"): (
        FOLDER,
        FOLDER,
        AS_FOLDER_SHORTCUT,
        eligible.DRIFT,
    ),
    ("contradicts installed", "Table not installed"): (
        TABLE,
        TABLE,
        None,
        eligible.DRIFT,
    ),
    ("contradicts installed", "Warehouse pointer installed as a Table"): (
        HOUSE_POINTER,
        HOUSE_POINTER,
        AS_TABLE,
        eligible.DRIFT,
    ),
}
REGISTRY_STATES = (
    "matches",
    "row missing",
    "contradicts declared",
    "contradicts installed",
    "brand new",
)


@weaver_test()
@pytest.mark.parametrize("case", list(DECISIONS), ids=" / ".join)
def test_the_registry_decides_whether_no_impact_applies(case):
    declared, registered, installed, decision = DECISIONS[case]
    assert eligible.eligibility(declared, registered, installed) == decision


@weaver_test()
def test_every_registry_state_is_in_the_decision_table():
    # A brand-new object has nothing installed, so it never changed and never
    # reaches the decision: its lifecycle cell proves it is built as ever.
    assert {state for state, _ in DECISIONS} == set(REGISTRY_STATES) - {"brand new"}
    refused = {d for (*_kinds, d) in DECISIONS.values()} & set(eligible.REFUSED)
    assert refused == set(eligible.REFUSED)


@weaver_test()
def test_no_impact_keeps_data_only_where_all_three_agree():
    """Over every combination: in place only when the Registry records exactly
    the declared kind and nothing installed contradicts it, and the ordinary
    rules for an agreeing View or pointer, which holds no data; else
    refused."""

    declared_kinds = (TABLE, VIEW, FOLDER, LAKE_POINTER, HOUSE_POINTER, None)
    registered_kinds = (*declared_kinds[:-1], None)
    installed_kinds = (
        AS_TABLE,
        AS_VIEW,
        AS_FOLDER,
        AS_LAKE_SHORTCUT,
        AS_FOLDER_SHORTCUT,
        None,
    )
    for declared, registered, installed in itertools.product(
        declared_kinds, registered_kinds, installed_kinds
    ):
        decision = eligible.eligibility(declared, registered, installed)
        agree = (
            registered is not None
            and declared == registered
            and installed is not None
            and installed.type == registered.type
            and installed.role in (None, registered.role)
        )
        case = (declared, registered, installed, decision)
        if not agree:
            assert decision in eligible.REFUSED, case
        elif registered.role == "shortcut" or registered.type == "view":
            assert decision == incremental.REBUILT, case
        else:
            assert decision == incremental.IN_PLACE, case


def _registry_row(life, short) -> dict:
    return life.registered(NODES[short].identity)


def _forget_row(life, short) -> None:
    from weaver.catalogue.tables import REGISTRY

    identity = NODES[short].identity
    for tables in life.rows.values():
        rows = tables.get(REGISTRY.name, [])
        rows[:] = [r for r in rows if life_identity(r) != identity]


def life_identity(row) -> str:
    from support.build_lifecycle import _identity_text

    return _identity_text(row)


def _install_as_shortcut(life, short) -> None:
    """The inventory lists the object as a OneLake shortcut, while its Registry
    row says Weaver owns it."""

    node = NODES[short]
    life.physical[node.target].setdefault("shortcut_tables", set()).add(node.name)


#: Registry state -> (subject, how the estate is put in that state, outcome).
#: Each changes the subject's description, so it is a changed object.
REGISTRY_CELLS = {
    "matches": None,
    "row missing": ("T", lambda life: _forget_row(life, "T"), REFUSED),
    "contradicts declared": (
        "T",
        lambda life: _registry_row(life, "T").update(object_role="shortcut"),
        REFUSED,
    ),
    "contradicts installed": (
        "T",
        lambda life: _install_as_shortcut(life, "T"),
        REFUSED,
    ),
    "brand new": ("N", None, "built normally"),
}
#: Why a Registry state needs no cell of its own here.
REGISTRY_COVERED = {
    "matches": (
        "every metadata and comparison cell of the matrix above is a matching "
        "row, by every route"
    ),
}
NEW_TABLE = f"{SALES}/Tables/Sales__N.py"


@weaver_test()
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("state", REGISTRY_STATES)
def test_a_registry_state_under_a_broad_no_impact(life, state, route, tmp_path):
    """``no_impact: .*`` with one object in each Registry state.

    A refusal names the object, what the Registry records, what is declared
    and what is installed, and gives both remedies; nothing runs and nothing
    changes. A brand-new object is built as ever: a broad pattern never
    blocks it.
    """

    covered = REGISTRY_COVERED.get(state)
    if covered is not None:
        pytest.skip(f"covered: {covered}")
    subject, prepare, outcome = REGISTRY_CELLS[state]
    if subject == "N":
        life.edit(NEW_TABLE, python_table("Sales.N", ["Sales.Up"]))
    else:
        for path, text in EDITS[("lakehouse_table", "metadata")].items():
            life.edit(path, text)
        prepare(life)
    pattern = {"no_impact": [".*"]}
    if route == "flags":
        step = life.build(cli=["--no-impact", ".*", "--non-interactive"])
    elif route == "policy":
        path = tmp_path / "policy.yml"
        path.write_text("no_impact:\n  - '.*'\n", encoding="utf-8")
        step = life.build(answer=True, build_policy=str(path))
    else:
        bundle = tmp_path / "bundle"
        step = life.build(bundle_only=True, bundle_path=str(bundle), **pattern)
        if step.error is None:
            step = life.install(bundle)
    if outcome == REFUSED:
        before = snapshot(life)
        message = failed(step)
        identity = NODES[subject].identity
        assert message is not None and MISMATCH in message, message
        line = next(x for x in message.splitlines() if identity in x)
        registered, declared, installed = {
            "row missing": ("no row", "a Table (Data)", "a Table is installed"),
            "contradicts declared": (
                "a Table (Shortcut)",
                "a Table (Data)",
                "a Table is installed",
            ),
            "contradicts installed": (
                "a Table (Data)",
                "a Table (Data)",
                "a Table (Shortcut) is installed",
            ),
        }[state]
        assert f"the Registry records {registered}" in line, line
        assert f"the document declares {declared}" in line, line
        assert installed in line, line
        assert "name it in both rebuild and no_impact" in message, message
        assert "mark it Prohibit rebuild and run an ordinary Build" in message
        assert not step.calls, step.calls
        assert snapshot(life) == before
        return
    message = failed(step)
    assert message is None, message
    assert step.result.succeeded, step.statuses
    row = life.registered(f"{SALES}/Tables/Sales.N")
    assert row is not None and row["object_type"] == "table", row
    assert life.content(TARGETS[SALES], "tables", "Sales.N") == "empty"
    assert_settled(life)


@weaver_test()
def test_an_unregistered_table_recovers_through_prohibit_rebuild(life):
    """The remedy the refusal gives: mark it Prohibit rebuild and run an
    ordinary Build, which keeps and registers it; then no_impact applies.

    That Build sees it as changed, since it has no row, so like any changed
    Prohibit rebuild object it is kept and its readers are rebuilt."""

    before = snapshot(life)
    _forget_row(life, "T")
    life.edit(NODES["T"].path, python_table("Sales.T", ["Sales.Up"], protected=True))
    kept = life.build(answer=True)
    assert kept.error is None and kept.result.succeeded, kept.statuses
    assert _registry_row(life, "T") is not None
    assert_data_kept(life, before, "T")
    assert_rebuilt(life, before, "TR", kept)
    life.load()
    before = snapshot(life)

    life.edit(
        NODES["T"].path,
        python_table("Sales.T", ["Sales.Up"], protected=True, comparison=True),
    )
    step = life.build(no_impact=[NODES["T"].name])
    assert step.error is None and step.result.succeeded, step.statuses
    assert NODES["T"].identity in map(str, step.result.selection.in_place)
    assert_data_kept(life, before, "T")
    assert_untouched(life, before, "TR")
    assert_settled(life)


# --- a changed Prohibit rebuild object impacts its readers ------------------------


@weaver_test()
def test_a_prohibit_rebuild_folder_running_a_changed_helper_impacts_its_readers(
    life,
):
    """The production pattern: a T1 Folder whose imported lib/ helper changes
    counts as changed. Prohibit rebuild keeps its files, and the Tables
    reading it are rebuilt, because they read what its new code writes."""

    life.edit(NODES["FI"].path, folder("Raw.FI", imports=IMPORT_H, protected=True))
    marked = life.build()
    assert marked.error is None and marked.result.succeeded, marked.statuses
    life.load()
    before = snapshot(life)

    life.edit(HELPER_PATH, HELPER + "# revised\n")
    preview = life.build(dry_run=True)
    assert preview.error is None, preview.error
    said_of = {e["name"]: said(e) for e in effects(preview)}
    assert "Prohibit rebuild" in said_of[NODES["FI"].name], said_of
    assert "impact from Raw.FI" in said_of[NODES["FIR"].name], said_of
    step = life.build()
    assert step.error is None and step.result.succeeded, step.statuses
    assert not step.asked
    assert_data_kept(life, before, "FI")
    assert_rebuilt(life, before, "FIR", step)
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

    decided = incremental.outcome

    def dropped(**given):
        found = decided(**given)
        if found.itself == incremental.IN_PLACE:
            return incremental.Outcome(incremental.REBUILT, readers=False)
        return found

    life.edit(*next(iter(EDITS[("lakehouse_table", "metadata")].items())))
    monkeypatch.setattr(incremental, "outcome", dropped)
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
def test_the_install_selection_counts_what_is_updated_in_place_and_materialised(
    life, tmp_path
):
    directives = _two_in_place(life)
    borrow(life, "F")
    life.edit(*next(iter(EDITS[("folder", "metadata")].items())))
    directives["no_impact"].append(NODES["F"].name)
    step = life.build(**directives)
    assert step.error is None and step.result.succeeded, step.statuses
    lines = [" ".join(line.split()) for line in step.reported]
    # Sales holds T in place and materialises F; Reporting holds W in place.
    assert lines.count("updated in place 1") == 2, step.reported
    assert lines.count("materialised 1") == 1, step.reported

    borrow(life, "FO")
    life.edit(*next(iter(EDITS[("lakehouse_table", "metadata")].items())))
    life.edit(NODES["FO"].path, folder("Raw.Other", described="Revised."))
    shown = life.build(
        cli=[
            "--bundle-only",
            f"--bundle-path={tmp_path / 'bundle'}",
            "--no-impact",
            NODES["T"].name,
            "--no-impact",
            NODES["FO"].name,
        ]
    )
    assert shown.cli["code"] == 0, shown.cli
    printed = [" ".join(line.split()) for line in shown.cli["stdout"].splitlines()]
    assert "updated in place 1" in printed, printed
    assert "materialised 1" in printed, printed


@weaver_test()
def test_the_command_line_help_states_the_three_rules():
    """``--rebuild``, ``--no-impact`` and ``--build-policy`` state the model
    briefly, and point to AGENTS.md for the tables."""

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
    rebuild = helps["--rebuild"]
    for said_ in (
        "Drop and rebuild the objects",
        "though unchanged",
        "Naming a Prohibit rebuild object here rebuilds it, after a confirmation",
    ):
        assert said_ in rebuild, (said_, rebuild)
    no_impact = helps["--no-impact"]
    for said_ in (
        "out of the change, as if their signatures had not changed",
        "their readers are not impacted",
        "One that changed keeps its data while its metadata, load procedure and "
        "module still go",
        "a mirrored one is materialised",
        "refused before any work if its declared, _.Registry and installed types "
        "differ (for a mirrored one, declared and _.Registry only)",
        "Named in --rebuild too, it is rebuilt and its readers are not impacted.",
        "AGENTS.md, Build selection, has the tables.",
    ):
        assert said_ in no_impact, (said_, no_impact)
    policy = helps["--build-policy"]
    assert "meaning what --rebuild and --no-impact mean" in policy, policy
    for text in (no_impact, policy):
        assert "until a Build with it has succeeded" in text, text
        assert "rerunning with it is safe" in text, text
    assert len(no_impact) < 1000 and len(policy) < 400, (no_impact, policy)


# --- Rule 3: a mirrored (borrowed) object is materialised --------------------------


def borrow(life, short: str) -> None:
    """Record ``short`` as borrowed from a source estate, as Mirror leaves it:
    a ``_.Mirror`` row, and a shortcut (a wrapper View in a Warehouse) where
    the object stood."""

    from weaver.catalogue.tables import MIRROR as MIRROR_TABLE
    from weaver.declaration.model import WeaverItemId

    node = NODES[short]
    item_type, item_name = node.identity.split("/")[:2]
    schema, object_name = node.name.split(".")
    if node.area == "folders":
        schema = f"Files/{schema}"  # how the catalogue stores a Files schema
    warehouse = item_type == "Warehouse"
    physical = (
        "view" if warehouse else ("folder" if node.area == "folders" else "table")
    )
    life.rows.setdefault(WeaverItemId(item_type, item_name), {}).setdefault(
        MIRROR_TABLE.name, []
    ).append(
        {
            "item_type": item_type,
            "item_name": item_name,
            "schema_name": schema,
            "object_name": object_name,
            "source_workspace_name": "Source",
            "source_target_name": f"{node.target}_Source",
            "source_schema_name": schema,
            "source_object_name": object_name,
            "physical_type": physical,
        }
    )
    held = life.physical.setdefault(node.target, {})
    if warehouse:
        held["tables"].discard(node.name)
        held.setdefault("views", set()).add(node.name)
    else:
        held.setdefault(f"shortcut_{node.area}", set()).add(node.name)
    life.contents.pop((node.target, node.area, node.name.casefold()), None)


#: Mirrored kind -> (subject, its reader, the comparison-only or metadata edit).
MIRRORED = {
    "mirrored_lakehouse_table": ("T", "TR", ("lakehouse_table", "comparison")),
    "mirrored_folder": ("F", "FR", ("folder", "metadata")),
    "mirrored_warehouse_table": ("W", "WR", ("warehouse_table", "comparison")),
}


@weaver_test()
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("kind", list(MIRRORED))
def test_rule_3_a_changed_mirrored_object_under_no_impact_is_materialised(
    life, kind, route, tmp_path
):
    """Materialised exactly as an edited borrowed Prohibit rebuild object is:
    its source rows are copied in, its retained bookmark stays, its new load
    definition is deployed and set Pending, and its readers are not
    impacted. It is never refused for being mirrored."""

    subject, reader, edit = MIRRORED[kind]
    borrow(life, subject)
    for path, text in EDITS[edit].items():
        life.edit(path, text)
    cell = Cell(edit[0], edit[1], "no_impact", route)
    preview = life.build(dry_run=True, **options(cell, tmp_path))
    assert preview.error is None, preview.error
    node = NODES[subject]
    assert node.identity in map(str, preview.selection.materialised)
    own = [e for e in effects(preview) if e["name"] == node.name]
    assert [e["consequence"] for e in own] == ["materialised"], own
    assert "materialised by" in said(own[0]), own

    before = snapshot(life)
    _result, bookmark = life.status(node.identity)
    step = run(life, cell, tmp_path)
    assert failed(step) is None, failed(step)
    assert step.result.succeeded, step.statuses
    assert not step.asked, step.asked
    slug = node.identity.replace("/", "--")
    assert f"materialise-{slug}" in step.calls, step.calls
    if node.area == "tables":
        assert f"verify-{slug}" in step.calls, step.calls
    assert life.content(node.target, node.area, node.name) == "copied"
    assert not life.table_rows("Mirror")
    result, kept_bookmark = life.status(node.identity)
    assert kept_bookmark == bookmark and not is_sentinel(kept_bookmark)
    assert result == "pending"
    assert (
        life.registered(node.identity)["signature"] != before[subject][0]["signature"]
    )
    assert_untouched(life, before, reader)
    assert_settled(life)


# --- Rule 2's exception: a mirrored Prohibit rebuild object ----------------------

#: (state, directive) -> the specification's row, with its directives as the
#: matrix names them.
MIRRORED_PROHIBIT_REBUILD = {
    (state, directive): spec.RULE_2_MIRRORED[(state, named)]
    for (state, named) in spec.RULE_2_MIRRORED
    for directive, alias in zip(DIRECTIVES, spec.DIRECTIVES)
    if alias == named
}
#: Every route acts alike (the matrix proves it cell by cell), so each cell
#: takes one. The command line, given no --yes, proves rebuild never asks.
_MIRROR_ROUTE = {"neither": "bundle", "no_impact": "policy"}


@weaver_test()
@pytest.mark.parametrize(
    "cell", list(MIRRORED_PROHIBIT_REBUILD), ids=lambda cell: "-".join(cell)
)
def test_rule_2_a_touched_mirrored_prohibit_rebuild_object_is_materialised(
    life, cell, tmp_path
):
    """A mirror holds none of its own data. Touched in any way, it is
    materialised without asking, and its readers follow the ordinary rules:
    impacted unless no_impact names it. The next Build plans nothing."""

    state, directive = cell
    decided = MIRRORED_PROHIBIT_REBUILD[cell]
    assert decided.itself == incremental.MATERIALISED
    borrow(life, "G")
    edit = (
        REACHED
        if state == "is only reached"
        else EDITS[("prohibit_rebuild", "comparison")]
    )
    for path, text in edit.items():
        life.edit(path, text)
    given = Cell(
        "prohibit_rebuild", state, directive, _MIRROR_ROUTE.get(directive, "flags")
    )
    node = NODES["G"]
    preview = life.build(dry_run=True, **options(given, tmp_path))
    assert preview.error is None, preview.error
    assert node.identity in map(str, preview.selection.materialised)
    own = [e for e in effects(preview) if e["name"] == node.name]
    assert [e["consequence"] for e in own] == ["materialised"], own
    assert not preview.selection.overridden

    before = snapshot(life)
    if given.route == "flags":
        step = life.build(cli=[*flags(given), "--non-interactive"])
    else:
        step = run(life, given, tmp_path)
    assert failed(step) is None, failed(step)
    assert step.result.succeeded, step.statuses
    assert not step.asked, step.asked
    slug = node.identity.replace("/", "--")
    assert f"materialise-{slug}" in step.calls, step.calls
    assert life.content(node.target, node.area, node.name) == "copied"
    assert not life.table_rows("Mirror")
    if decided.readers:
        assert_rebuilt(life, before, "GR", step)
    else:
        assert_untouched(life, before, "GR")
    assert_settled(life)


# --- a pointer on a View no_impact alone names ------------------------------------

MART = "Warehouse/Mart"
POINTED_TARGETS = {**TARGETS, MART: "Mart_WH"}
#: Reporting points at the Lakehouse View Sales.V, and Mart at the Warehouse
#: View Sales.WV; a Table reads each pointer.
POINTED = {
    "lakehouse_view": ("V", f"{REPORTING}/Sales.PV", (REPORTING, "Sales.PVR")),
    "warehouse_view": ("WV", f"{MART}/Sales.PW", (MART, "Sales.MT")),
}


def _reads(object_id, pointer):
    return f"""/*
Table ID: {object_id}

Description: A table.

Lineage: ${pointer}

Primary key: Id

Dependencies:
  - {pointer}
*/
select cast(Id as int) as Id from {pointer}
"""


def _pointed_project():
    files = project()
    files[NODES["P"].path] = (
        pointer() + f"  {REPORTING}/Sales.PV: {SALES}/Tables/Sales.V\n"
    )
    files[f"{REPORTING}/Sales.PVR.sql"] = _reads("Sales.PVR", "Sales.PV")
    files[f"{MART}/schemas/Sales.yml"] = "Schema ID: Sales\nDescription: Sales.\n"
    files[f"{MART}/shortcuts.yml"] = (
        f"logical:\n  {MART}/Sales.PW: {REPORTING}/Sales.WV\n"
    )
    files[f"{MART}/Sales.MT.sql"] = _reads("Sales.MT", "Sales.PW")
    return files


@pytest.fixture(scope="module")
def pointed(tmp_path_factory):
    monkeypatch = pytest.MonkeyPatch()
    try:
        life = Lifecycle(
            tmp_path_factory.mktemp("pointed") / "repo",
            _pointed_project(),
            monkeypatch,
            targets=POINTED_TARGETS,
        )
        first = life.build()
        assert first.error is None and first.result.succeeded, first.statuses
        life.load()
        return copy.deepcopy((life.rows, life.physical, life.contents))
    finally:
        monkeypatch.undo()


@weaver_test()
@pytest.mark.parametrize("kind", list(POINTED))
def test_a_pointer_on_a_view_no_impact_alone_names_is_refreshed(
    pointed, kind, tmp_path, monkeypatch
):
    """A View holds no data, so the ordinary rules redefine it with a new
    build datetime. The pointer on it is refreshed in the same Build, so its
    reader stays loaded and the next ordinary Build plans nothing."""

    life = Lifecycle(
        tmp_path / "repo",
        _pointed_project(),
        monkeypatch,
        targets=POINTED_TARGETS,
    )
    life.rows, life.physical, life.contents = copy.deepcopy(pointed)
    subject, pointer_identity, (reader_item, reader) = POINTED[kind]
    reader_target = POINTED_TARGETS[reader_item]
    reader_identity = f"{reader_item}/{reader}"
    node = NODES[subject]
    edit = EDITS[("view" if kind == "lakehouse_view" else "warehouse_view", "metadata")]
    for path, text in edit.items():
        life.edit(path, text)
    pointer_row = copy.deepcopy(life.registered(pointer_identity))
    reader_row = copy.deepcopy(life.registered(reader_identity))
    reader_status = life.status(reader_identity)
    assert life.content(reader_target, "tables", reader) == "loaded"

    step = life.build(no_impact=[node.name])
    assert step.error is None and step.result.succeeded, step.statuses
    impact = step.selection.impact
    assert pointer_identity in {str(i) for i in impact.impacted_descendants}
    assert pointer_identity not in {str(i) for i in impact.held}
    assert (
        life.registered(pointer_identity)["build_datetime"]
        != pointer_row["build_datetime"]
    ), "the pointer was not refreshed"
    assert life.registered(reader_identity) == reader_row
    assert life.status(reader_identity) == reader_status
    assert life.content(reader_target, "tables", reader) == "loaded"

    settled_step = life.build(dry_run=True)
    assert settled_step.error is None, settled_step.error
    assert not settled_step.selection.selected_for_build
    assert not settled_step.selection.selected_for_drop
    after = life.build()
    assert after.error is None and after.result.succeeded, after.statuses
    assert life.content(reader_target, "tables", reader) == "loaded"


# --- Rule 4: downstream outside the Build ------------------------------------------

#: A cut whose object gets a new build datetime all the same, with a pointer on
#: it in Reporting: (edits, instruction, the pointer and reader outside Sales).
DOWNSTREAM = {
    "both": (
        {},
        dict(rebuild=["Sales.Up"], no_impact=["Sales.Up"]),
        (f"{REPORTING}/Sales.P", "Sales.W"),
    ),
    "view": (
        EDITS[("view", "metadata")],
        dict(no_impact=[NODES["V"].name]),
        (f"{REPORTING}/Sales.PV", "Sales.PVR"),
    ),
}


@weaver_test()
@pytest.mark.parametrize("case", list(DOWNSTREAM))
def test_rule_4_no_impact_with_downstream_outside_the_build_is_refused(
    pointed, case, tmp_path, monkeypatch
):
    """A Build narrowed to Sales would re-date the object and leave the pointer
    on it in Reporting older than its source, so the next ordinary Build would
    empty its reader. It is refused before any work, naming them; the same
    Build over every item succeeds, and the next ordinary Build plans
    nothing."""

    life = Lifecycle(
        tmp_path / "repo", _pointed_project(), monkeypatch, targets=POINTED_TARGETS
    )
    life.rows, life.physical, life.contents = copy.deepcopy(pointed)
    edits, given, (pointer_identity, reader) = DOWNSTREAM[case]
    for path, text in edits.items():
        life.edit(path, text)
    before = (copy.deepcopy(life.rows), copy.deepcopy(life.contents))

    narrowed = life.build(items=[SALES], **given)
    assert narrowed.error is not None
    message = str(narrowed.error)
    assert message.startswith("no-impact but there is downstream outside this Build"), (
        message
    )
    assert pointer_identity in message and f"{REPORTING}/{reader}" in message
    assert message.endswith(f"Include those items in the Build: {REPORTING}."), message
    assert not narrowed.calls, narrowed.calls
    assert (life.rows, life.contents) == before

    whole = life.build(**given)
    assert whole.error is None and whole.result.succeeded, whole.statuses
    assert_settled(life)
    assert life.content(TARGETS[REPORTING], "tables", reader) == "loaded"


def _chained_project():
    """Mart also points at Reporting's pointer Sales.PV, and Sales.MQ reads it."""

    files = _pointed_project()
    files[f"{MART}/shortcuts.yml"] += f"  {MART}/Sales.PQ: {REPORTING}/Sales.PV\n"
    files[f"{MART}/Sales.MQ.sql"] = _reads("Sales.MQ", "Sales.PQ").replace(
        "Lineage: $Sales.PQ", "Lineage: A pointer."
    )
    return files


@weaver_test()
def test_rule_4_a_reader_in_another_item_than_a_refreshed_pointer_is_downstream(
    tmp_path, monkeypatch
):
    """Freshness compares a reader in another item than a pointer with that
    pointer. A View no_impact names refreshes Reporting's Sales.PV, and Mart's
    Sales.PQ on it, so Mart's Sales.MQ would be older than Sales.PV and the
    next ordinary Build would empty it. Even over every item, that Build is
    refused before any work, unless it rebuilds Sales.MQ too."""

    life = Lifecycle(
        tmp_path / "repo", _chained_project(), monkeypatch, targets=POINTED_TARGETS
    )
    first = life.build()
    assert first.error is None and first.result.succeeded, first.statuses
    life.load()
    for path, text in EDITS[("view", "metadata")].items():
        life.edit(path, text)
    before = (copy.deepcopy(life.rows), copy.deepcopy(life.contents))

    refused = life.build(no_impact=[NODES["V"].name])
    assert refused.error is not None
    message = str(refused.error)
    assert message.startswith("no-impact but there is downstream outside this Build")
    assert f"{REPORTING}/Sales.PV: read by {MART}/Sales.MQ" in message, message
    assert f"name them in rebuild too: {MART}/Sales.MQ." in message, message
    assert not refused.calls, refused.calls
    assert (life.rows, life.contents) == before

    handled = life.build(no_impact=[NODES["V"].name], rebuild=["Sales.MQ"])
    assert handled.error is None and handled.result.succeeded, handled.statuses
    assert_settled(life)
