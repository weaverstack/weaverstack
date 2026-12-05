"""The specification of ``rebuild``, ``no_impact`` and Prohibit rebuild, cell by cell.

The model:

1. ``rebuild``: the object is a candidate for normal treatment, as if its
   signature had changed. This overrides Prohibit rebuild.
2. ``no_impact``: the object is taken out of the change, as if its signature
   had not changed, but its metadata, procedure and module still go. This is
   refused if the declared type, the Registry type and the physical type
   differ. For a mirrored object, the physical type is not considered.
3. Both: ``rebuild`` overrides for the object itself, and its descendants are
   not impacted.

Each table below is a table of the specification, written out by hand once,
and each test is named after the row it proves. The decisions are pure
functions: :func:`weaver.build_bundle.incremental.outcome` for what happens
to an object and its readers, and :func:`weaver.build_bundle.in_place.eligibility`
for what ``no_impact`` alone does to a changed one, or why it refuses. The lifecycle matrix in
``test_build_no_impact_matrix_cycle.py`` derives its expected outcomes from
these tables and proves them end to end, by every route.
"""

from __future__ import annotations

import pytest
from support.weaver_test import weaver_test

from weaver.build_bundle import in_place as eligible
from weaver.build_bundle.incremental import (
    HELD,
    IN_PLACE,
    KEPT,
    MATERIALISED,
    REBUILT,
    REFUSED,
    Outcome,
    outcome,
    protected,
)

DIRECTIVES = {
    "neither": dict(rebuild=False, no_impact=False),
    "rebuild": dict(rebuild=True, no_impact=False),
    "no_impact only": dict(rebuild=False, no_impact=True),
    "both": dict(rebuild=True, no_impact=True),
}

# --- Rule 1: the four directives, for a changed (or requested) object ------------

#: Named in -> (the object itself, its readers impacted).
RULE_1 = {
    "neither": Outcome(REBUILT, readers=True),
    "rebuild": Outcome(REBUILT, readers=True),
    "no_impact only": Outcome(IN_PLACE, readers=False),
    "both": Outcome(REBUILT, readers=False),
}


@weaver_test()
@pytest.mark.parametrize("named", list(RULE_1))
def test_rule_1_a_changed_object_named_in(named):
    assert (
        outcome(changed=True, prohibit_rebuild=False, **DIRECTIVES[named])
        == (RULE_1[named])
    )


@weaver_test()
@pytest.mark.parametrize("named", ["rebuild", "both"])
def test_rule_1_a_requested_unchanged_object_named_in(named):
    """``rebuild`` treats it as if its signature had changed."""

    assert (
        outcome(changed=False, prohibit_rebuild=False, **DIRECTIVES[named])
        == (RULE_1[named])
    )


# --- Rule 2: Prohibit rebuild -------------------------------------------------------

#: (A Prohibit rebuild object that..., named in) -> (itself, readers impacted).
RULE_2 = {
    ("changed", "neither"): Outcome(KEPT, readers=True),
    ("changed", "no_impact only"): Outcome(IN_PLACE, readers=False),
    ("changed", "rebuild"): Outcome(REBUILT, readers=True),
    ("changed", "both"): Outcome(REBUILT, readers=False),
    ("is only reached", "neither"): Outcome(KEPT, readers=False),
    ("is only reached", "no_impact only"): Outcome(HELD, readers=False),
    ("is only reached", "rebuild"): Outcome(REBUILT, readers=True),
    ("is only reached", "both"): Outcome(REBUILT, readers=False),
}


@weaver_test()
@pytest.mark.parametrize("cell", list(RULE_2), ids=" / ".join)
def test_rule_2_a_prohibit_rebuild_object_that(cell):
    state, named = cell
    assert (
        outcome(changed=state == "changed", prohibit_rebuild=True, **DIRECTIVES[named])
        == (RULE_2[cell])
    )


@weaver_test()
@pytest.mark.parametrize("named", list(DIRECTIVES))
def test_rule_2_prohibit_rebuild_never_changes_what_happens_to_readers_of_a_changed_object(
    named,
):
    """Only the object's own rebuild is stopped: its readers fare as an
    unprotected object's do."""

    protected, ordinary = (
        outcome(changed=True, prohibit_rebuild=flag, **DIRECTIVES[named])
        for flag in (True, False)
    )
    assert protected.readers == ordinary.readers


@weaver_test()
def test_rule_2_in_short_no_impact_makes_a_changed_object_an_ad_hoc_prohibit_rebuild():
    """Kept, as Prohibit rebuild keeps one, but its readers are not impacted."""

    ad_hoc = outcome(
        changed=True, rebuild=False, no_impact=True, prohibit_rebuild=False
    )
    protected = outcome(
        changed=True, rebuild=False, no_impact=False, prohibit_rebuild=True
    )
    assert ad_hoc.itself in (IN_PLACE, KEPT) and protected.itself == KEPT
    assert not ad_hoc.readers and protected.readers


#: Rule 2's exception: a mirrored (borrowed) Prohibit rebuild object holds none
#: of its own data. A touched mirror is materialised, and nothing asks first;
#: its readers follow the ordinary rules.
RULE_2_MIRRORED = {
    ("changed", "neither"): Outcome(MATERIALISED, readers=True),
    ("changed", "no_impact only"): Outcome(MATERIALISED, readers=False),
    ("changed", "rebuild"): Outcome(MATERIALISED, readers=True),
    ("changed", "both"): Outcome(MATERIALISED, readers=False),
    ("is only reached", "neither"): Outcome(MATERIALISED, readers=True),
    ("is only reached", "no_impact only"): Outcome(MATERIALISED, readers=False),
    ("is only reached", "rebuild"): Outcome(MATERIALISED, readers=True),
    ("is only reached", "both"): Outcome(MATERIALISED, readers=False),
}


@weaver_test()
@pytest.mark.parametrize("cell", list(RULE_2_MIRRORED), ids=" / ".join)
def test_rule_2_a_mirrored_prohibit_rebuild_object_that(cell):
    from types import SimpleNamespace

    from weaver.build_bundle.materialisation import protected_mirrors
    from weaver.declaration.metadata import TABLE as TABLE_KIND
    from weaver.declaration.model import parse_installed_identity

    identity = parse_installed_identity("Lakehouse/Sales/Tables/Sales.G")
    source = SimpleNamespace(
        kind=TABLE_KIND, document=SimpleNamespace(prohibit_rebuild=True)
    )
    repository = SimpleNamespace(source_documents={identity: source})
    registered = {identity: SimpleNamespace(object_role="data")}
    # Only a guarded object asks first (``BuildSelection.overridden``).
    guarded = protected(repository, registered, {identity}, identity)
    assert not guarded
    state, named = cell
    decided = outcome(
        changed=state == "changed",
        prohibit_rebuild=guarded,
        mirror=identity in protected_mirrors(repository, [identity], {identity}),
        kinds=lambda: MATERIALISED,
        **DIRECTIVES[named],
    )
    assert decided == RULE_2_MIRRORED[cell]


@weaver_test()
def test_a_pointer_is_never_held_it_is_refreshed_and_passes_nothing_on():
    """A pointer holds no data, so impact reaching one ``no_impact`` names
    refreshes it over its own address."""

    assert outcome(
        changed=False, rebuild=False, no_impact=True, pointer=True
    ) == Outcome(REBUILT, readers=False)


#: An unprotected object only reached: rebuilt and passing impact on, unless
#: no_impact holds it.
REACHED = {
    "neither": Outcome(REBUILT, readers=True),
    "rebuild": Outcome(REBUILT, readers=True),
    "no_impact only": Outcome(HELD, readers=False),
    "both": Outcome(REBUILT, readers=False),
}


@weaver_test()
@pytest.mark.parametrize("named", list(DIRECTIVES))
def test_an_unprotected_object_only_reached(named):
    assert (
        outcome(changed=False, prohibit_rebuild=False, **DIRECTIVES[named])
        == REACHED[named]
    )


# --- Rules 3 and 4: how no_impact alone keeps a changed object, or refuses it -------

TABLE = eligible.Kind("table", "data")
VIEW = eligible.Kind("view", "data")
FOLDER = eligible.Kind("folder", "data")
POINTER = eligible.Kind("table", "shortcut")
AS_TABLE = eligible.Kind("table")
AS_VIEW = eligible.Kind("view")
AS_FOLDER = eligible.Kind("folder")
AS_SHORTCUT = eligible.Kind("table", "shortcut")
AS_FOLDER_SHORTCUT = eligible.Kind("folder", "shortcut")

#: Spec row -> (declared, Registry, installed, mirrored, decision).
RULES_3_AND_4 = {
    # Rule 3: kept, metadata and load artefacts updated in place.
    "rule 3: a Table keeps its data": (
        TABLE,
        TABLE,
        AS_TABLE,
        False,
        IN_PLACE,
    ),
    "rule 3: a Folder keeps its files": (
        FOLDER,
        FOLDER,
        AS_FOLDER,
        False,
        IN_PLACE,
    ),
    "rule 3: a View has no data: the ordinary rules redefine it": (
        VIEW,
        VIEW,
        AS_VIEW,
        False,
        REBUILT,
    ),
    "rule 3: a mirrored Lakehouse Table is materialised": (
        TABLE,
        TABLE,
        AS_SHORTCUT,
        True,
        MATERIALISED,
    ),
    "rule 3: a mirrored Folder is materialised": (
        FOLDER,
        FOLDER,
        AS_FOLDER_SHORTCUT,
        True,
        MATERIALISED,
    ),
    "rule 3: a mirrored Warehouse table, a wrapper View, is materialised": (
        TABLE,
        TABLE,
        AS_VIEW,
        True,
        MATERIALISED,
    ),
    "rule 3: a mirrored View is redefined": (
        VIEW,
        VIEW,
        AS_VIEW,
        True,
        REBUILT,
    ),
    "rule 3: a mirrored object is never refused for being mirrored, whatever stands": (
        TABLE,
        TABLE,
        None,
        True,
        MATERIALISED,
    ),
    # Rule 4: Registry mismatch.
    "rule 4: installed with no Registry row": (
        TABLE,
        None,
        AS_TABLE,
        False,
        eligible.MISSING_ROW,
    ),
    "rule 4: the Registry kind differs from the declared, Table to View": (
        VIEW,
        TABLE,
        AS_TABLE,
        False,
        eligible.KIND_CHANGE,
    ),
    "rule 4: the Registry kind differs from the declared, View to Table": (
        TABLE,
        VIEW,
        AS_VIEW,
        False,
        eligible.KIND_CHANGE,
    ),
    "rule 4: the Registry kind differs from the declared, Table to pointer": (
        POINTER,
        TABLE,
        AS_TABLE,
        False,
        eligible.KIND_CHANGE,
    ),
    "rule 4: the Registry kind differs from the declared, pointer to Table": (
        TABLE,
        POINTER,
        AS_SHORTCUT,
        False,
        eligible.KIND_CHANGE,
    ),
    "rule 4: the Registry kind differs from the declared, Folder to Table": (
        TABLE,
        FOLDER,
        AS_FOLDER,
        False,
        eligible.KIND_CHANGE,
    ),
    "rule 4: the Registry kind differs from what is installed": (
        TABLE,
        TABLE,
        AS_SHORTCUT,
        False,
        eligible.DRIFT,
    ),
    "rule 4: the Registry kind differs from what is installed, nothing": (
        TABLE,
        TABLE,
        None,
        False,
        eligible.DRIFT,
    ),
    "rule 4: mirrored, the declared type differs from the Registry type": (
        VIEW,
        TABLE,
        AS_SHORTCUT,
        True,
        eligible.KIND_CHANGE,
    ),
    "rule 4: mirrored, no Registry row": (
        TABLE,
        None,
        AS_SHORTCUT,
        True,
        eligible.MISSING_ROW,
    ),
    # A pointer holds no data: kinds agreeing, it keeps the ordinary rules.
    "a pointer whose kinds agree is repointed": (
        POINTER,
        POINTER,
        AS_SHORTCUT,
        False,
        REBUILT,
    ),
}


@weaver_test()
@pytest.mark.parametrize("row", list(RULES_3_AND_4))
def test_no_impact_alone_on_a_changed_object(row):
    declared, registered, installed, mirrored, decision = RULES_3_AND_4[row]
    assert (
        eligible.eligibility(declared, registered, installed, borrowed=mirrored)
        == decision
    )
    # The outcome reads it: a refusal refuses the Build.
    decided = outcome(
        changed=True, rebuild=False, no_impact=True, kinds=lambda: decision
    )
    assert decided == Outcome(
        REFUSED if decision in eligible.REFUSED else decision, readers=False
    )


@weaver_test()
def test_rule_4_mirrored_objects_compare_the_declared_type_with_the_registry_only():
    """Whatever stands at a mirrored object's address, only the document and
    the Registry decide."""

    for declared, registered in ((TABLE, TABLE), (VIEW, TABLE), (FOLDER, FOLDER)):
        decisions = {
            eligible.eligibility(declared, registered, installed, borrowed=True)
            for installed in (
                AS_TABLE,
                AS_VIEW,
                AS_FOLDER,
                AS_SHORTCUT,
                AS_FOLDER_SHORTCUT,
                None,
            )
        }
        assert len(decisions) == 1, (declared, registered, decisions)
        assert decisions <= {MATERIALISED, eligible.KIND_CHANGE}


@weaver_test()
def test_rule_4_the_refusal_names_what_each_says_and_both_remedies():
    from weaver.errors import BuildError

    with pytest.raises(BuildError) as raised:
        eligible.refuse_ineligible(
            [("Lakehouse/Sales/Tables/Sales.T", "--no-impact", VIEW, TABLE, AS_TABLE)]
        )
    message = str(raised.value)
    assert message.startswith(
        "registry type and declared type mismatch, cannot use no-impact"
    )
    assert (
        "the Registry records a Table (Data), the document declares a View (Data), "
        "and a Table is installed"
    ) in message
    assert "name it in both rebuild and no_impact" in message
    assert "mark it Prohibit rebuild and run an ordinary Build" in message
