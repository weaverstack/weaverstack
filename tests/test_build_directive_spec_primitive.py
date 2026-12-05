"""The Build selection rules, over every combination of what can touch an object.

AGENTS.md, Build selection, states the rules. Each case here is one object
``X``, read by ``R``, reading ``A``, all Lakehouse Tables, and one combination
of six facts about ``X``:

- **changed**: its document changed;
- **reached**: ``A`` changed, so impact arrives at ``X``;
- **rebuild** and **no_impact**: the directives that name ``X``;
- **Prohibit rebuild**: its document protects its data;
- **mirror**: ``_.Mirror`` records it as borrowed.

That is 64 cases. Each is selected by
:func:`weaver.build_bundle.incremental.select_build` and compared with what
:func:`expected` derives from the rules, written in the specification's own
precedence order. Three things are compared: what happens to ``X``, whether
its reader ``R`` is impacted, and whether ``X``'s build date moves. A mirror
follows the table under hierarchy rule 1: copied in untouched when
``no_impact`` alone touches it, copied in and Pending when it is impacted and
Prohibit rebuild, and built fresh otherwise.

The second half is the Registry refusal: :func:`~weaver.build_bundle.in_place.eligible`
over each disagreement between the document, the Registry and what is
installed, and the refusal itself through ``select_build``.
"""

from __future__ import annotations

import itertools

import pytest
from support.weaver_test import weaver_test
from targeted.factories import (
    document_id,
    lakehouse_table,
    registered_document,
    single_document_repository,
    target_inventory,
)

from weaver.build_bundle import in_place
from weaver.build_bundle.incremental import declared_signatures, select_build
from weaver.build_bundle.policy import NO_IMPACT, REBUILD, BuildDirectives, Directive
from weaver.errors import BuildError

A, X, R = "DWG.A", "DWG.X", "DWG.R"

AXES = ("changed", "reached", "rebuild", "no_impact", "prohibit_rebuild", "mirror")
CASES = [
    dict(zip(AXES, values)) for values in itertools.product((False, True), repeat=6)
]

#: What a Build does to ``X``.
UNTOUCHED = "untouched"
COPIED = "copied in untouched: data, Bookmark, LoadStatus and date as they are"
MATERIALISED = "materialised: copied in, Pending, Bookmark kept"
REBUILT = "rebuilt: dropped, created and Pending"
KEPT = "kept by Prohibit rebuild: Pending, Bookmark kept, never dropped"
IN_PLACE = "in place: properties updated, data and definition untouched"


def expected(
    *, changed, reached, rebuild, no_impact, prohibit_rebuild, mirror
) -> tuple[str, bool, bool]:
    """``(what happens to X, R impacted, X's build date moves)``, from the rules."""

    if not (changed or reached or rebuild):
        return UNTOUCHED, False, False
    # R3: a change impacts X and its descendants. ``rebuild`` applies R3 as
    # though X's definition had changed; ``no_impact`` sets aside R3 for X's
    # own change only, never an ancestor's that reaches it. R3a: impact is
    # recorded exactly when R3 applies, so the date moves exactly then.
    impacted = reached or ((changed or rebuild) and not no_impact)
    # Rule 4's subject: changed, named in no_impact and not rebuild, not reached.
    alone = changed and no_impact and not rebuild and not reached
    if rebuild:
        decided = REBUILT  # 1, 2. rebuild, overriding Prohibit rebuild; a mirror too
    elif mirror:
        # 1. A mirror follows production (R4): what prod keeps is copied in,
        # what prod drops and reloads is built fresh.
        decided = COPIED if alone else MATERIALISED if prohibit_rebuild else REBUILT
    elif prohibit_rebuild and not alone:
        decided = KEPT  # 3. Prohibit rebuild (R5); its exception is rule 4
    elif alone:
        decided = IN_PLACE  # 4. no_impact
    else:
        decided = REBUILT  # 5. normal
    return decided, impacted, impacted


def case_id(case) -> str:
    return "-".join(axis for axis in AXES if case[axis]) or "nothing"


def table(object_id: str, *, reads: str | None = None, protect: bool = False) -> str:
    extra = f"\nDependencies:\n  - {reads}" if reads else ""
    extra += "\nProhibit rebuild: true" if protect else ""
    return lakehouse_table(object_id).replace(
        "Lineage: A source system.", "Lineage: A source system." + extra
    )


@pytest.fixture(scope="module")
def estates(tmp_path_factory):
    """``A`` → ``X`` → ``R``, once with ``X`` protected and once not."""

    found = {}
    for protect in (False, True):
        found[protect] = single_document_repository(
            tmp_path_factory.mktemp("protected" if protect else "ordinary"),
            documents={
                "Tables/DWG__A.py": table(A),
                "Tables/DWG__X.py": table(X, reads=A, protect=protect),
                "Tables/DWG__R.py": table(R, reads=X),
            },
        )
    return found


def selected(repository, case):
    identities = {name: document_id(name) for name in (A, X, R)}
    signatures = declared_signatures(repository, set(identities.values()))
    stale = {A} if case["reached"] else set()
    stale |= {X} if case["changed"] else set()
    registered = {
        identity: registered_document(
            name,
            signature="an-old-hash" if name in stale else signatures[identity],
        )
        for name, identity in identities.items()
    }
    directives = BuildDirectives(
        tuple(
            Directive(kind, X, (identities[X],))
            for kind, named in (
                (REBUILD, case["rebuild"]),
                (NO_IMPACT, case["no_impact"]),
            )
            if named
        )
    )
    return select_build(
        repository,
        registered,
        selected=set(identities.values()),
        inventories={
            identities[X].item: target_inventory(tables=(A, X, R)),
        },
        mirrored={identities[X]} if case["mirror"] else set(),
        directives=directives,
    )


def observed(selection) -> tuple[str, bool, bool]:
    x, r = document_id(X), document_id(R)
    built, dropped = set(selection.selected_for_build), set(selection.selected_for_drop)
    if x in selection.in_place:
        decided = IN_PLACE
    elif x in selection.materialised:
        assert x in built and x not in dropped
        decided = COPIED if x in selection.alone else MATERIALISED
    elif x in selection.prohibited:
        assert x in built and x not in dropped
        decided = KEPT
    elif x in dropped:
        assert x in built
        decided = REBUILT
    else:
        decided = UNTOUCHED
    # Decertified and published again with a new date, unless it is kept.
    moved = x in built and x not in selection.kept_date
    return decided, r in selection.impact.impacted, moved


@weaver_test()
@pytest.mark.parametrize("case", CASES, ids=case_id)
def test_the_rules_decide_each_combination(estates, case):
    selection = selected(estates[case["prohibit_rebuild"]], case)

    assert observed(selection) == expected(**case)
    # Rebuilding a Prohibit rebuild object, a mirror's included, asks first.
    asks = case["rebuild"] and case["prohibit_rebuild"]
    assert (document_id(X) in selection.overridden) == asks
    # Copied in or built fresh, a mirror stops being borrowed.
    x = document_id(X)
    assert (x in selection.deregistered) == (
        case["mirror"] and x in selection.selected_for_build
    )


@weaver_test()
def test_the_matrix_covers_every_combination():
    assert len(CASES) == 64
    assert len({case_id(case) for case in CASES}) == 64


# --- the Registry must agree before no_impact alone touches an object --------------

TABLE = in_place.Kind("table", "data")
VIEW = in_place.Kind("view", "data")
FOLDER = in_place.Kind("folder", "data")
POINTER = in_place.Kind("table", "shortcut")
AS_TABLE = in_place.Kind("table")
AS_VIEW = in_place.Kind("view")
AS_FOLDER = in_place.Kind("folder")
AS_SHORTCUT = in_place.Kind("table", "shortcut")
AS_FOLDER_SHORTCUT = in_place.Kind("folder", "shortcut")

#: Case -> (declared, Registry, installed, mirrored, eligible).
REGISTRY_CASES = {
    "a Table whose kinds agree": (TABLE, TABLE, AS_TABLE, False, True),
    "a Folder whose kinds agree": (FOLDER, FOLDER, AS_FOLDER, False, True),
    "a View whose kinds agree": (VIEW, VIEW, AS_VIEW, False, True),
    "a pointer whose kinds agree": (POINTER, POINTER, AS_SHORTCUT, False, True),
    "a mirrored Lakehouse Table": (TABLE, TABLE, AS_SHORTCUT, True, True),
    "a mirrored Folder": (FOLDER, FOLDER, AS_FOLDER_SHORTCUT, True, True),
    "a mirrored Warehouse table, a wrapper View": (TABLE, TABLE, AS_VIEW, True, True),
    "a mirrored object, whatever stands": (TABLE, TABLE, None, True, True),
    "installed with no Registry row": (TABLE, None, AS_TABLE, False, False),
    "declared a View, registered a Table": (VIEW, TABLE, AS_TABLE, False, False),
    "declared a Table, registered a View": (TABLE, VIEW, AS_VIEW, False, False),
    "declared a pointer, registered a Table": (POINTER, TABLE, AS_TABLE, False, False),
    "declared a Table, registered a pointer": (
        TABLE,
        POINTER,
        AS_SHORTCUT,
        False,
        False,
    ),
    "declared a Table, registered a Folder": (TABLE, FOLDER, AS_FOLDER, False, False),
    "registered a Table, a shortcut installed": (
        TABLE,
        TABLE,
        AS_SHORTCUT,
        False,
        False,
    ),
    "registered a Table, nothing installed": (TABLE, TABLE, None, False, False),
    "mirrored, declared a View, registered a Table": (
        VIEW,
        TABLE,
        AS_SHORTCUT,
        True,
        False,
    ),
    "mirrored, no Registry row": (TABLE, None, AS_SHORTCUT, True, False),
}


@weaver_test()
@pytest.mark.parametrize("case", list(REGISTRY_CASES))
def test_no_impact_alone_needs_the_registry_to_agree(case):
    declared, registered, installed, mirrored, agrees = REGISTRY_CASES[case]

    assert (
        in_place.eligible(declared, registered, installed, borrowed=mirrored) == agrees
    )


@weaver_test()
def test_a_mirror_compares_the_declared_kind_with_the_registry_only():
    for declared, registered in ((TABLE, TABLE), (VIEW, TABLE), (FOLDER, FOLDER)):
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
def test_no_impact_alone_on_an_object_with_no_registry_row_is_refused(estates, mirror):
    """Refused before anything is decided, naming what each of the three says."""

    repository = estates[False]
    x = document_id(X)
    registered = {
        identity: registered_document(identity, signature=signature)
        for identity, signature in declared_signatures(
            repository, {document_id(A), document_id(R)}
        ).items()
    }
    with pytest.raises(BuildError) as raised:
        select_build(
            repository,
            registered,
            selected={document_id(A), x, document_id(R)},
            inventories={x.item: target_inventory(tables=(A, X, R))},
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
    """The refusal is rule 4's: impact reaching it decides it normally."""

    repository = estates[False]
    x = document_id(X)
    registered = {
        identity: registered_document(identity, signature="an-old-hash")
        for identity in (document_id(A), document_id(R))
    }
    selection = select_build(
        repository,
        registered,
        selected={document_id(A), x, document_id(R)},
        inventories={x.item: target_inventory(tables=(A, X, R))},
        directives=BuildDirectives((Directive(NO_IMPACT, X, (x,)),)),
    )
    assert x in selection.selected_for_drop
