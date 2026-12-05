"""The Build selection truth table, row for row.

AGENTS.md, Build selection, states two questions and answers them in four
tables. Each row below is one row of those tables: what touches an object
``X``, and what the Build does about it.

- **What happens to X itself.** By default an impacted X is rebuilt.
  ``rebuild`` forces that. "Keep" is ``no_rebuild`` (a directive, for this
  Build) or the Prohibit rebuild property (on the document): X is altered with
  its data kept and set to load.
- **Does X's change go further.** By default yes; ``no_impact`` says no. The
  build date follows this question only. ``no_impact`` is ignored when an
  ancestor's change reaches X.

Left of the arrow are the inputs: the kind of X, whether its own definition
changed or an ancestor's change reaches it, and what names it. Right of the
arrow are the effects: what happens to X, whether its reader ``R`` is
impacted, whether X's build date moves, X's LoadStatus, whether its data is
kept, and whether ``rebuild`` asks first. Each row runs
:func:`weaver.build_bundle.incremental.select_build` over ``A`` → ``X`` →
``R`` and reads every effect off the selection and the run state the planner
establishes from it.

The last section is the Registry refusal for an object whose own change
``no_impact`` sets aside: :func:`~weaver.build_bundle.in_place.eligible` over
each disagreement between the document, the Registry and what is installed,
and the refusal itself through ``select_build``.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass

import pytest
from support.weaver_test import weaver_test
from targeted.factories import (
    document_id,
    folder_document,
    lakehouse_table,
    logical_shortcuts,
    registered_document,
    single_document_repository,
    spark_view,
    target_inventory,
)

from weaver.build_bundle import in_place
from weaver.build_bundle.incremental import declared_signatures, select_build
from weaver.build_bundle.policy import (
    NO_IMPACT,
    NO_REBUILD,
    REBUILD,
    BuildDirectives,
    Directive,
)
from weaver.build_bundle.runtime_tables import (
    runtime_state_establishment,
    view_state_establishment,
)
from weaver.catalogue.tables import BOOKMARK, LOAD_STATUS
from weaver.errors import BuildError

# --- the vocabulary of the tables -----------------------------------------------

Y, N, EITHER = "✓", "–", "either"

# What touches X.
CHANGED = "changed"  # its own definition changed, and nothing reaches it
UNCHANGED = "unchanged"  # nothing changed, and nothing reaches it
REACHED = "reached"  # an ancestor's change reaches it; X itself changed or not

# Keep.
PROPERTY = "property"  # Prohibit rebuild, on the document
NO_REBUILD_ = "no_rebuild"  # the directive, for this Build

# What X is: table 4.
TABLE, FOLDER, VIEW, SHORTCUT, MIRROR, NEW = (
    "Table",
    "Folder",
    "View",
    "shortcut",
    "mirror",
    "new",
)

# What happens to X.
REBUILT = "rebuilt"
KEPT = "altered, data kept, set to load"
UNTOUCHED = "untouched"
FRESH = "built fresh, no copy"
COPIED = "copied in, then as a kept Table"
BUILT = "built normally"
REFUSED = "refused before any work"

IMPACTED, NOT_IMPACTED = "impacted", "not impacted"
MOVES, KEPT_DATE = "moves", "kept"
PENDING, SUCCEEDED, AS_IT_IS = "Pending", "Succeeded", "as it is"
RESET, DATA_KEPT, NONE = "reset", "kept", "none"


@dataclass(frozen=True)
class Row:
    table: str
    kind: str
    touched: str
    rebuild: str
    keep: str
    no_impact: str
    x: str
    readers: str = ""
    date: str = ""
    load: str = ""
    data: str = ""
    asks: str = N


# fmt: off
ROWS = [
    # 1. X's own definition changed, and no other change reaches it.
    #       kind   X        rebuild keep         no_impact  -> X       readers       date       LoadStatus data       asks
    Row("1", TABLE, CHANGED, N,     N,           N,         REBUILT, IMPACTED,     MOVES,     PENDING,   RESET),
    Row("1", TABLE, CHANGED, N,     PROPERTY,    N,         KEPT,    IMPACTED,     MOVES,     PENDING,   DATA_KEPT),
    Row("1", TABLE, CHANGED, N,     NO_REBUILD_, N,         KEPT,    IMPACTED,     MOVES,     PENDING,   DATA_KEPT),
    Row("1", TABLE, CHANGED, N,     N,           Y,         REBUILT, NOT_IMPACTED, KEPT_DATE, PENDING,   RESET),
    # The ilovegov deploy: Prohibit rebuild and no_impact.
    Row("1", TABLE, CHANGED, N,     PROPERTY,    Y,         KEPT,    NOT_IMPACTED, KEPT_DATE, PENDING,   DATA_KEPT),
    Row("1", TABLE, CHANGED, N,     NO_REBUILD_, Y,         KEPT,    NOT_IMPACTED, KEPT_DATE, PENDING,   DATA_KEPT),
    Row("1", TABLE, CHANGED, Y,     N,           N,         REBUILT, IMPACTED,     MOVES,     PENDING,   RESET),
    Row("1", TABLE, CHANGED, Y,     N,           Y,         REBUILT, NOT_IMPACTED, KEPT_DATE, PENDING,   RESET),
    Row("1", TABLE, CHANGED, Y,     PROPERTY,    N,         REBUILT, IMPACTED,     MOVES,     PENDING,   RESET,     Y),
    Row("1", TABLE, CHANGED, Y,     PROPERTY,    Y,         REBUILT, NOT_IMPACTED, KEPT_DATE, PENDING,   RESET,     Y),
    Row("1", TABLE, CHANGED, Y,     NO_REBUILD_, EITHER,    REFUSED),

    # 2. X unchanged, and nothing reaches it.
    Row("2", TABLE, UNCHANGED, N,   N,           EITHER,    UNTOUCHED, NOT_IMPACTED, KEPT_DATE, AS_IT_IS, DATA_KEPT),
    Row("2", TABLE, UNCHANGED, N,   PROPERTY,    EITHER,    UNTOUCHED, NOT_IMPACTED, KEPT_DATE, AS_IT_IS, DATA_KEPT),
    Row("2", TABLE, UNCHANGED, N,   NO_REBUILD_, EITHER,    UNTOUCHED, NOT_IMPACTED, KEPT_DATE, AS_IT_IS, DATA_KEPT),
    # rebuild: as table 1, as though X had changed.
    Row("2", TABLE, UNCHANGED, Y,   N,           N,         REBUILT, IMPACTED,     MOVES,     PENDING,   RESET),
    Row("2", TABLE, UNCHANGED, Y,   N,           Y,         REBUILT, NOT_IMPACTED, KEPT_DATE, PENDING,   RESET),
    Row("2", TABLE, UNCHANGED, Y,   PROPERTY,    N,         REBUILT, IMPACTED,     MOVES,     PENDING,   RESET,     Y),
    Row("2", TABLE, UNCHANGED, Y,   PROPERTY,    Y,         REBUILT, NOT_IMPACTED, KEPT_DATE, PENDING,   RESET,     Y),
    Row("2", TABLE, UNCHANGED, Y,   NO_REBUILD_, EITHER,    REFUSED),

    # 3. X reached by an ancestor's change that goes further. no_impact on X is
    # ignored, and the result is the same whether or not X's own definition
    # also changed.
    Row("3", TABLE, REACHED, N,     N,           EITHER,    REBUILT, IMPACTED,     MOVES,     PENDING,   RESET),
    Row("3", TABLE, REACHED, N,     PROPERTY,    EITHER,    KEPT,    IMPACTED,     MOVES,     PENDING,   DATA_KEPT),
    Row("3", TABLE, REACHED, N,     NO_REBUILD_, EITHER,    KEPT,    IMPACTED,     MOVES,     PENDING,   DATA_KEPT),
    Row("3", TABLE, REACHED, Y,     N,           EITHER,    REBUILT, IMPACTED,     MOVES,     PENDING,   RESET),
    Row("3", TABLE, REACHED, Y,     PROPERTY,    EITHER,    REBUILT, IMPACTED,     MOVES,     PENDING,   RESET,     Y),
    Row("3", TABLE, REACHED, Y,     NO_REBUILD_, EITHER,    REFUSED),

    # 4. By kind. A Folder is as a Table.
    Row("4", FOLDER, CHANGED, N,    N,           N,         REBUILT, IMPACTED,     MOVES,     PENDING,   RESET),
    Row("4", FOLDER, CHANGED, N,    PROPERTY,    N,         KEPT,    IMPACTED,     MOVES,     PENDING,   DATA_KEPT),
    Row("4", FOLDER, CHANGED, N,    NO_REBUILD_, Y,         KEPT,    NOT_IMPACTED, KEPT_DATE, PENDING,   DATA_KEPT),
    Row("4", FOLDER, CHANGED, Y,    PROPERTY,    N,         REBUILT, IMPACTED,     MOVES,     PENDING,   RESET,     Y),
    # A View stores nothing: "altered, data kept" is the same as rebuilt, and
    # rebuild asks nothing.
    Row("4", VIEW, CHANGED, N,      N,           N,         REBUILT, IMPACTED,     MOVES,     SUCCEEDED, NONE),
    Row("4", VIEW, CHANGED, N,      PROPERTY,    N,         REBUILT, IMPACTED,     MOVES,     SUCCEEDED, NONE),
    Row("4", VIEW, CHANGED, N,      NO_REBUILD_, Y,         REBUILT, NOT_IMPACTED, KEPT_DATE, SUCCEEDED, NONE),
    Row("4", VIEW, REACHED, N,      PROPERTY,    EITHER,    REBUILT, IMPACTED,     MOVES,     SUCCEEDED, NONE),
    Row("4", VIEW, CHANGED, Y,      PROPERTY,    N,         REBUILT, IMPACTED,     MOVES,     SUCCEEDED, NONE),
    # Nor does a shortcut: it is repointed with its new definition.
    Row("4", SHORTCUT, CHANGED, N,  N,           N,         REBUILT, IMPACTED,     MOVES,     AS_IT_IS,  NONE),
    Row("4", SHORTCUT, CHANGED, N,  NO_REBUILD_, N,         REBUILT, IMPACTED,     MOVES,     AS_IT_IS,  NONE),
    Row("4", SHORTCUT, CHANGED, N,  N,           Y,         REBUILT, NOT_IMPACTED, KEPT_DATE, AS_IT_IS,  NONE),
    Row("4", SHORTCUT, REACHED, N,  NO_REBUILD_, EITHER,    REBUILT, IMPACTED,     MOVES,     AS_IT_IS,  NONE),
    # A mirror in dev: rebuilt is built fresh, with no copy; kept is copied in.
    Row("4", MIRROR, CHANGED, N,    N,           N,         FRESH,   IMPACTED,     MOVES,     PENDING,   RESET),
    Row("4", MIRROR, CHANGED, N,    PROPERTY,    N,         COPIED,  IMPACTED,     MOVES,     PENDING,   DATA_KEPT),
    Row("4", MIRROR, CHANGED, N,    NO_REBUILD_, N,         COPIED,  IMPACTED,     MOVES,     PENDING,   DATA_KEPT),
    Row("4", MIRROR, CHANGED, N,    N,           Y,         FRESH,   NOT_IMPACTED, KEPT_DATE, PENDING,   RESET),
    Row("4", MIRROR, CHANGED, N,    PROPERTY,    Y,         COPIED,  NOT_IMPACTED, KEPT_DATE, PENDING,   DATA_KEPT),
    Row("4", MIRROR, REACHED, N,    N,           EITHER,    FRESH,   IMPACTED,     MOVES,     PENDING,   RESET),
    Row("4", MIRROR, REACHED, N,    PROPERTY,    EITHER,    COPIED,  IMPACTED,     MOVES,     PENDING,   DATA_KEPT),
    Row("4", MIRROR, CHANGED, Y,    PROPERTY,    N,         FRESH,   IMPACTED,     MOVES,     PENDING,   RESET,     Y),
    Row("4", MIRROR, CHANGED, Y,    NO_REBUILD_, N,         REFUSED),
    # A new object: built normally; the directives have nothing to act on.
    Row("4", NEW, CHANGED, N,       N,           N,         BUILT,   NOT_IMPACTED, MOVES,     PENDING,   NONE),
    Row("4", NEW, CHANGED, Y,       N,           N,         BUILT,   NOT_IMPACTED, MOVES,     PENDING,   NONE),
    Row("4", NEW, CHANGED, N,       NO_REBUILD_, Y,         BUILT,   NOT_IMPACTED, MOVES,     PENDING,   NONE),
    Row("4", NEW, CHANGED, N,       PROPERTY,    Y,         BUILT,   NOT_IMPACTED, MOVES,     PENDING,   NONE),
]
# fmt: on


@dataclass(frozen=True)
class Case:
    """One row with ``either`` resolved. ``changed`` says, for a reached X,
    whether its own definition changed too."""

    row: Row
    changed: bool
    no_impact: bool

    @property
    def id(self) -> str:
        r = self.row
        named = [
            *(["rebuild"] if r.rebuild == Y else []),
            *([r.keep] if r.keep != N else []),
            *(["no_impact"] if self.no_impact else []),
        ]
        touched = r.touched + (
            "+changed" if r.touched == REACHED and self.changed else ""
        )
        return f"{r.table}-{r.kind}-{touched}-{'+'.join(named) or 'nothing'}"


def expand(row: Row) -> list[Case]:
    no_impacts = (False, True) if row.no_impact == EITHER else (row.no_impact == Y,)
    changes = (False, True) if row.touched == REACHED else (row.touched == CHANGED,)
    return [
        Case(row, changed, no_impact)
        for changed, no_impact in itertools.product(changes, no_impacts)
    ]


CASES = [case for one in ROWS for case in expand(one)]


# --- the estate: A -> X -> R, X of each kind ---------------------------------------

ITEM, RAW = "Lakehouse/Sales", "Lakehouse/Raw"
A, X, R = "DWG.A", "DWG.X", "DWG.R"
FOLDER_X = f"{ITEM}/Files/Raw.X"


def table(object_id, *, reads=None, protect=False) -> str:
    extra = f"\nDependencies:\n  - {reads}" if reads else ""
    extra += "\nProhibit rebuild: true" if protect else ""
    return lakehouse_table(object_id).replace(
        "Lineage: A source system.", "Lineage: A source system." + extra
    )


@dataclass(frozen=True)
class Estate:
    repository: object
    selected: frozenset
    a: object
    x: object
    r: object
    installed: dict  # identity -> (object_type, object_role)
    inventories: dict


def build_estate(root, kind: str, protect: bool) -> Estate:
    """``A`` → ``X`` → ``R`` in ``Lakehouse/Sales``, with ``X`` of ``kind``.

    A Folder reads nothing Weaver manages, so it has no ``A``. A shortcut ``X``
    points at ``A`` in ``Lakehouse/Raw``.
    """

    guard = "\nProhibit rebuild: true" if protect else ""
    root = root / kind / ("protected" if protect else "plain")
    a, x, r = document_id(A), document_id(X), document_id(R)
    documents = {"Tables/DWG__A.py": table(A), "Tables/DWG__R.py": table(R, reads=X)}
    schemas, tables, views, folders = ("DWG",), [A, R], [], []
    x_kind = ("table", "data")
    if kind in (TABLE, MIRROR, NEW):
        documents["Tables/DWG__X.py"] = table(X, reads=A, protect=protect)
        tables += [] if kind == NEW else [X]
    elif kind == VIEW:
        documents["Tables/DWG.X.sql"] = spark_view(X, depends_on=A).replace(
            "\n*/", f"{guard}\n*/", 1
        )
        views.append(X)
        x_kind = ("view", "data")
    elif kind == FOLDER:
        a, x = None, document_id(FOLDER_X)
        del documents["Tables/DWG__A.py"]
        documents["Files/Raw__X.py"] = folder_document("Raw.X").replace(
            'File key: "*.csv"', f'File key: "*.csv"{guard}'
        )
        # R reads the Folder by importing it.
        documents["Tables/DWG__R.py"] = table(R).replace(
            "from weaver import Table",
            "from Files.Raw__X import Raw__X\nfrom weaver import Table",
        )
        schemas, tables, folders = ("DWG", "Raw"), [R], ["Raw.X"]
        x_kind = ("folder", "data")
    elif kind == SHORTCUT:
        a = document_id(f"{RAW}/Tables/{A}")
        del documents["Tables/DWG__A.py"]
        single_document_repository(
            root, item=RAW, documents={"Tables/DWG__A.py": table(A)}
        )
        path, text = logical_shortcuts(ITEM, **{X: f"{RAW}/Tables/{A}"})
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text, encoding="utf-8")
        tables = [R, X]
        x_kind = ("table", "shortcut")
    repository = single_document_repository(root, schemas=schemas, documents=documents)
    inventories = {
        x.item: target_inventory(
            tables=tuple(tables),
            views=tuple(views),
            folders=tuple(folders),
            folder_schemas=("Raw",) if folders else (),
        )
    }
    if kind == SHORTCUT:
        inventories[a.item] = target_inventory(target_name="Raw_LH", tables=(A,))
    installed = {r: ("table", "data")} | ({} if a is None else {a: ("table", "data")})
    if kind != NEW:
        installed[x] = x_kind
    selected = frozenset(identity for identity in (a, x, r) if identity is not None)
    return Estate(repository, selected, a, x, r, installed, inventories)


@pytest.fixture(scope="module")
def estates(tmp_path_factory):
    root = tmp_path_factory.mktemp("estates")
    return {
        (kind, protect): build_estate(root, kind, protect)
        for kind in (TABLE, FOLDER, VIEW, SHORTCUT, MIRROR, NEW)
        for protect in (False, True)
        if not (kind == SHORTCUT and protect)  # a shortcut has no document to say so
    }


# --- one row, run, and its effects read back --------------------------------------


@dataclass(frozen=True)
class Effects:
    x: str
    readers: str = ""
    date: str = ""
    load: str = ""
    data: str = ""
    asks: str = N


def declared(case: Case) -> Effects:
    r = case.row
    return Effects(r.x, r.readers, r.date, r.load, r.data, r.asks)


def run(estate: Estate, case: Case):
    """Select this row's Build, and establish its run state as the planner does."""

    r = case.row
    touched = set()
    if r.touched == REACHED:
        touched.add(estate.a or estate.x)
    if case.changed:
        touched.add(estate.x)
    signatures = declared_signatures(estate.repository, set(estate.installed))
    registered = {
        identity: registered_document(
            identity,
            object_type=object_type,
            object_role=object_role,
            signature="an-old-hash" if identity in touched else signatures[identity],
        )
        for identity, (object_type, object_role) in estate.installed.items()
    }
    directives = BuildDirectives(
        tuple(
            Directive(kind, X, (estate.x,))
            for kind, named in (
                (REBUILD, r.rebuild == Y),
                (NO_REBUILD, r.keep == NO_REBUILD_),
                (NO_IMPACT, case.no_impact),
            )
            if named
        )
    )
    selection = select_build(
        estate.repository,
        registered,
        selected=estate.selected,
        inventories=estate.inventories,
        mirrored={estate.x} if r.kind == MIRROR else set(),
        directives=directives,
    )
    built, kept = set(selection.selected_for_build), set(selection.kept_data)
    items = tuple(estate.inventories)
    state = runtime_state_establishment(
        estate.repository, items=items, selected_for_build=built, preserved_data=kept
    )
    views = view_state_establishment(
        estate.repository, items=items, selected_for_build=built - kept
    )
    return selection, state, views


def observed(estate: Estate, case: Case) -> Effects:
    try:
        selection, state, views = run(estate, case)
    except BuildError:
        return Effects(REFUSED)
    x, kind = estate.x, case.row.kind
    built = set(selection.selected_for_build)

    def established(found, table) -> bool:
        return any(
            row["object_name"] == x.object_id.object
            for one in found
            if one.table == table.name
            for row in one.rows
        )

    if x in selection.impact.new:
        outcome = BUILT
    elif x in selection.materialised:
        outcome = COPIED
    elif x in selection.prohibited:
        outcome = KEPT
    elif x in built:
        outcome = FRESH if kind == MIRROR else REBUILT
    else:
        outcome = UNTOUCHED
    if established(views, LOAD_STATUS):
        load = SUCCEEDED
    elif established(state, LOAD_STATUS):
        load = PENDING
    else:
        load = AS_IT_IS
    if kind in (VIEW, SHORTCUT, NEW):
        data = NONE
    elif x in selection.selected_for_drop or established(state, BOOKMARK):
        data = RESET
    else:
        data = DATA_KEPT
    return Effects(
        outcome,
        readers=IMPACTED if estate.r in selection.impact.impacted else NOT_IMPACTED,
        date=MOVES if x in built and x not in selection.kept_date else KEPT_DATE,
        load=load,
        data=data,
        asks=Y if x in selection.overridden else N,
    )


@weaver_test()
@pytest.mark.parametrize("case", CASES, ids=lambda case: case.id)
def test_the_truth_table(estates, case):
    estate = estates[(case.row.kind, case.row.keep == PROPERTY)]

    assert observed(estate, case) == declared(case)


@weaver_test()
def test_tables_1_to_3_are_complete_for_a_table():
    keeps, flags = (N, PROPERTY, NO_REBUILD_), (True, False)

    def written(table):
        return {
            (case.changed, case.row.rebuild, case.row.keep, case.no_impact)
            for case in CASES
            if case.row.table == table and case.row.kind == TABLE
        }

    every = set(itertools.product((Y, N), keeps, flags))
    assert written("1") == {(True, *one) for one in every}
    assert written("2") == {(False, *one) for one in every}
    assert written("3") == {(changed, *one) for changed in flags for one in every}
    assert {case.row.kind for case in CASES} == {
        TABLE,
        FOLDER,
        VIEW,
        SHORTCUT,
        MIRROR,
        NEW,
    }
    assert len({case.id for case in CASES}) == len(CASES)


# --- the Registry must agree where no_impact sets a change aside --------------------

DATA_TABLE = in_place.Kind("table", "data")
DATA_VIEW = in_place.Kind("view", "data")
DATA_FOLDER = in_place.Kind("folder", "data")
POINTER = in_place.Kind("table", "shortcut")
AS_TABLE = in_place.Kind("table")
AS_VIEW = in_place.Kind("view")
AS_FOLDER = in_place.Kind("folder")
AS_SHORTCUT = in_place.Kind("table", "shortcut")
AS_FOLDER_SHORTCUT = in_place.Kind("folder", "shortcut")

#: Case -> (declared, Registry, installed, mirrored, eligible).
REGISTRY_CASES = {
    "a Table whose kinds agree": (DATA_TABLE, DATA_TABLE, AS_TABLE, False, True),
    "a Folder whose kinds agree": (DATA_FOLDER, DATA_FOLDER, AS_FOLDER, False, True),
    "a View whose kinds agree": (DATA_VIEW, DATA_VIEW, AS_VIEW, False, True),
    "a pointer whose kinds agree": (POINTER, POINTER, AS_SHORTCUT, False, True),
    "a mirrored Lakehouse Table": (DATA_TABLE, DATA_TABLE, AS_SHORTCUT, True, True),
    "a mirrored Folder": (DATA_FOLDER, DATA_FOLDER, AS_FOLDER_SHORTCUT, True, True),
    "a mirrored Warehouse table, a wrapper View": (
        DATA_TABLE,
        DATA_TABLE,
        AS_VIEW,
        True,
        True,
    ),
    "a mirrored object, whatever stands": (DATA_TABLE, DATA_TABLE, None, True, True),
    "installed with no Registry row": (DATA_TABLE, None, AS_TABLE, False, False),
    "declared a View, registered a Table": (
        DATA_VIEW,
        DATA_TABLE,
        AS_TABLE,
        False,
        False,
    ),
    "declared a Table, registered a View": (
        DATA_TABLE,
        DATA_VIEW,
        AS_VIEW,
        False,
        False,
    ),
    "declared a pointer, registered a Table": (
        POINTER,
        DATA_TABLE,
        AS_TABLE,
        False,
        False,
    ),
    "declared a Table, registered a pointer": (
        DATA_TABLE,
        POINTER,
        AS_SHORTCUT,
        False,
        False,
    ),
    "declared a Table, registered a Folder": (
        DATA_TABLE,
        DATA_FOLDER,
        AS_FOLDER,
        False,
        False,
    ),
    "registered a Table, a shortcut installed": (
        DATA_TABLE,
        DATA_TABLE,
        AS_SHORTCUT,
        False,
        False,
    ),
    "registered a Table, nothing installed": (
        DATA_TABLE,
        DATA_TABLE,
        None,
        False,
        False,
    ),
    "mirrored, declared a View, registered a Table": (
        DATA_VIEW,
        DATA_TABLE,
        AS_SHORTCUT,
        True,
        False,
    ),
    "mirrored, no Registry row": (DATA_TABLE, None, AS_SHORTCUT, True, False),
}


@weaver_test()
@pytest.mark.parametrize("case", list(REGISTRY_CASES))
def test_a_set_aside_change_needs_the_registry_to_agree(case):
    declared, registered, installed, mirrored, agrees = REGISTRY_CASES[case]

    assert (
        in_place.eligible(declared, registered, installed, borrowed=mirrored) == agrees
    )


@weaver_test()
def test_a_mirror_compares_the_declared_kind_with_the_registry_only():
    for declared, registered in (
        (DATA_TABLE, DATA_TABLE),
        (DATA_VIEW, DATA_TABLE),
        (DATA_FOLDER, DATA_FOLDER),
    ):
        found = {
            in_place.eligible(declared, registered, installed, borrowed=True)
            for installed in (
                AS_TABLE,
                AS_VIEW,
                AS_FOLDER,
                AS_SHORTCUT,
                AS_FOLDER_SHORTCUT,
                None,
            )
        }
        assert len(found) == 1, (declared, registered, found)


@weaver_test()
@pytest.mark.parametrize("mirror", [False, True], ids=["owned", "mirrored"])
def test_no_impact_on_an_object_with_no_registry_row_is_refused(estates, mirror):
    """Refused before anything is decided, naming what each of the three says."""

    estate = estates[(TABLE, False)]
    x = estate.x
    registered = {
        identity: registered_document(identity, signature=signature)
        for identity, signature in declared_signatures(
            estate.repository, {estate.a, estate.r}
        ).items()
    }
    with pytest.raises(BuildError) as raised:
        select_build(
            estate.repository,
            registered,
            selected=estate.selected,
            inventories=estate.inventories,
            mirrored={x} if mirror else set(),
            directives=BuildDirectives((Directive(NO_IMPACT, X, (x,)),)),
        )
    message = str(raised.value)
    assert message.startswith(in_place.MISMATCH)
    assert f"{x}, named in --no-impact: the Registry records no row" in message
    assert "the document declares a Table (Data)" in message
    assert "use rebuild" in message
    assert "mark the object Prohibit rebuild and run an ordinary Build" in message


@weaver_test()
def test_a_reached_object_is_not_refused(estates):
    """Impact reaching it ignores no_impact, so nothing is set aside."""

    estate = estates[(TABLE, False)]
    x = estate.x
    registered = {
        identity: registered_document(identity, signature="an-old-hash")
        for identity in (estate.a, estate.r)
    }
    selection = select_build(
        estate.repository,
        registered,
        selected=estate.selected,
        inventories=estate.inventories,
        directives=BuildDirectives((Directive(NO_IMPACT, X, (x,)),)),
    )
    assert x in selection.selected_for_drop
