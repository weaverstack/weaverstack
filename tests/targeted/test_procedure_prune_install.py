"""A build prunes Warehouse procedures that no Registry row claims.

A claimed procedure the repository no longer declares is removed through its
Registry row. A procedure the Warehouse holds without a claim, whether left
behind after a rename whose claims were lost or written by hand, is pruned
against the inventory as tables and views are, within the same scope. Weaver's
fixed ``_.Load``, ``_.Test`` and ``_.[Reconcile keys]`` are spared.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from factories import FixtureInventory, installed_catalogue, item_bindings, item_id
from support.weaver_test import weaver_test
from support.workspaces import WORKSPACE

from weaver.build_bundle import (
    BuildState,
    WarehouseBinding,
    generate_item_build_bundle,
)
from weaver.build_bundle.preview import preview_build
from weaver.catalogue.builtin import BUILTIN_ITEM
from weaver.declaration import parse_item_repository
from weaver.locations import Location
from weaver.store import FilesystemStore
from weaver.targets import ItemRef

WAREHOUSE = "Warehouse/Reporting"
PHYSICAL = "Reporting_WH"

SCHEMA = "Schema ID: Sales\nDescription: Sales objects.\n"

#: Procedures nothing declares: one beside the generated ones in ``_``, one in
#: an item schema.
HAND_WRITTEN = ("_.RefreshCache", "Sales.Recalculate")

#: Weaver's fixed procedures.
FIXED = ("_.Load", "_.Test", "_.Reconcile keys")


def _table(name: str) -> str:
    return f"""/*
Table ID: Sales.{name}
Description: Revenue by customer.
Lineage: A source system.
*/
select 1 as Id;
"""


def _view(name: str, *, table: str) -> str:
    return f"""/*
View ID: Sales.{name}
Description: Current revenue.
Lineage: $Sales.{table}
*/
select Id from Sales.{table};
"""


def _test(name: str, *, view: str) -> str:
    return f"""/*
Test ID: Sales.{name}
Description: The view reconciles.
Primary key: Id
*/
select Id from Sales.{view};
select Id from Sales.{view};
"""


def _assumption(name: str, *, view: str) -> str:
    return f"""/*
Assumption ID: Sales.{name}
Description: Every row has an Id.
*/
select Id from Sales.{view} where Id is null;
"""


def _repository(root: Path, *, table: str, view: str):
    for relative, text in {
        f"{WAREHOUSE}/schemas/Sales.yml": SCHEMA,
        f"{WAREHOUSE}/Sales.{table}.sql": _table(table),
        f"{WAREHOUSE}/Sales.{view}.sql": _view(view, table=table),
        f"{WAREHOUSE}/tests/Sales.{view}Reconciles.sql": _test(
            f"{view}Reconciles", view=view
        ),
        f"{WAREHOUSE}/assumptions/Sales.{view}HasIds.sql": _assumption(
            f"{view}HasIds", view=view
        ),
    }.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="")
    return parse_item_repository(Location(str(root)))


def _before(tmp_path: Path):
    return _repository(tmp_path / "before", table="Report", view="Live")


def _after(tmp_path: Path):
    return _repository(tmp_path / "after", table="Revenue", view="Current")


#: What the build before the rename installed, by the names it generated.
OLD_PROCEDURES = {
    "_.Load Sales.Report",
    "_.Test Sales.LiveReconciles",
    "_.Assumption Sales.LiveHasIds",
}


def _plan(
    repository,
    tmp_path: Path,
    *,
    installed,
    catalogue_from,
    strays=True,
    schemas=(),
):
    """Plan ``repository`` against the Warehouse ``installed`` left.

    ``strays`` adds the hand-written procedures, and ``schemas`` schemas the
    Warehouse holds that nothing declares. The fixed procedures are always
    there.
    """

    bindings = item_bindings((WAREHOUSE, PHYSICAL))
    bound = bindings.entries[0].to_bound_target()
    catalogue_binding = WarehouseBinding(
        ItemRef("Weaver_Control"), workspace_name=WORKSPACE
    )
    warehouse = FixtureInventory.from_repository(
        installed,
        item=WAREHOUSE,
        target_id=bound.id,
        kind=bound.kind,
        target_name=bound.name,
    )
    warehouse = replace(
        warehouse,
        schemas=tuple(sorted({*warehouse.schemas, *schemas})),
        procedures=tuple(
            sorted(
                set(warehouse.procedures)
                | set(FIXED)
                | set(HAND_WRITTEN if strays else ())
            )
        ),
    )
    inventories = {
        item_id(WAREHOUSE): warehouse,
        BUILTIN_ITEM: FixtureInventory.from_repository(
            installed,
            item=BUILTIN_ITEM,
            target_id=catalogue_binding.to_bound_target().id,
            kind="warehouse",
            target_name="Weaver_Control",
        ),
    }
    catalogue = installed_catalogue(catalogue_from, bindings)
    bundle = generate_item_build_bundle(
        repository,
        bindings=bindings,
        output=Location(str(tmp_path / "bundle")),
        store=FilesystemStore(),
        target_inventories=inventories,
        catalogue=catalogue,
        catalogue_binding=catalogue_binding,
    )
    preview = preview_build(
        bundle,
        repository=repository,
        bindings=bindings,
        state=BuildState(catalogue=catalogue, target_inventories=inventories),
    )
    return bundle, preview


def _dropped_procedures(bundle) -> list[str]:
    """Each procedure the plan removes, once per removal, from its changes."""

    changes = bundle.plan.build_envelope["target_changes"]
    return sorted(
        change["name"]
        for values in changes.values()
        for change in values
        if change["object_kind"] == "stored_procedure" and change["effect"] == "remove"
    )


def _kinds_by_id(bundle) -> dict[str, str]:
    return {action.id: action.kind for _s, _b, action in bundle.plan.actions()}


@weaver_test()
def test_a_rename_without_claims_prunes_the_old_generated_procedures(tmp_path):
    """The rename's claims are gone, so the inventory is the only witness."""

    bundle, _preview = _plan(
        _after(tmp_path),
        tmp_path,
        installed=_before(tmp_path),
        catalogue_from=_after(tmp_path / "claims"),
    )

    assert _dropped_procedures(bundle) == sorted(OLD_PROCEDURES | set(HAND_WRITTEN))
    changes = bundle.plan.build_envelope["target_changes"]
    kinds = _kinds_by_id(bundle)
    assert {
        kinds[change["action_id"]]
        for values in changes.values()
        for change in values
        if change["object_kind"] == "stored_procedure" and change["effect"] == "remove"
    } == {"prune_procedure"}


@weaver_test()
def test_a_pruned_procedure_drop_precedes_the_new_procedures(tmp_path):
    """Prune is ordered before runtime installation on the same Warehouse."""

    bundle, _preview = _plan(
        _after(tmp_path),
        tmp_path,
        installed=_before(tmp_path),
        catalogue_from=_after(tmp_path / "claims"),
    )
    actions = {action.id: action for _s, _b, action in bundle.plan.actions()}
    prunes = {i for i, a in actions.items() if a.kind == "prune_procedure"}
    installs = [a for a in actions.values() if a.kind == "build_procedure"]

    assert prunes and installs
    for install in installs:
        assert prunes <= set(install.settle_after) | set(install.depends_on)


@weaver_test()
def test_a_rename_with_claims_drops_each_old_procedure_once(tmp_path):
    """Claimed procedures go through their Registry rows, and prune spares them."""

    bundle, _preview = _plan(
        _after(tmp_path),
        tmp_path,
        installed=_before(tmp_path),
        catalogue_from=_before(tmp_path / "claims"),
    )

    assert _dropped_procedures(bundle) == sorted(OLD_PROCEDURES | set(HAND_WRITTEN))
    kinds = _kinds_by_id(bundle)
    changes = bundle.plan.build_envelope["target_changes"]
    by_name = {
        change["name"]: kinds[change["action_id"]]
        for values in changes.values()
        for change in values
        if change["object_kind"] == "stored_procedure" and change["effect"] == "remove"
    }
    assert {name for name, kind in by_name.items() if kind == "drop_procedure"} == (
        OLD_PROCEDURES
    )
    assert {name for name, kind in by_name.items() if kind == "prune_procedure"} == (
        set(HAND_WRITTEN)
    )


@weaver_test()
def test_hand_written_procedures_are_pruned_and_fixed_ones_spared(tmp_path):
    """Nothing declares or claims them, in ``_`` or in an item schema."""

    bundle, _preview = _plan(
        _before(tmp_path),
        tmp_path,
        installed=_before(tmp_path / "installed"),
        catalogue_from=_before(tmp_path / "claims"),
    )

    assert _dropped_procedures(bundle) == sorted(HAND_WRITTEN)
    assert not set(FIXED) & set(_dropped_procedures(bundle))


@weaver_test()
def test_a_no_op_build_plans_no_procedure_drop(tmp_path):
    bundle, preview = _plan(
        _before(tmp_path),
        tmp_path,
        installed=_before(tmp_path / "installed"),
        catalogue_from=_before(tmp_path / "claims"),
        strays=False,
    )

    assert _dropped_procedures(bundle) == []
    assert not {"prune_procedure", "drop_procedure"} & set(
        _kinds_by_id(bundle).values()
    )
    # What is left is catalogue publication, which touches no Warehouse object.
    assert {a["kind"] for a in preview.to_mapping()["actions"]} <= {
        "publish_catalogue",
        "publish_registry",
    }


@weaver_test()
def test_dry_run_shows_pruned_procedures_as_destructive_drops(tmp_path):
    _bundle, preview = _plan(
        _after(tmp_path),
        tmp_path,
        installed=_before(tmp_path),
        catalogue_from=_after(tmp_path / "claims"),
    )

    pruned = [
        action
        for action in preview.to_mapping()["actions"]
        if action["kind"] == "prune_procedure"
    ]
    assert {
        change["name"] for action in pruned for change in action["physical_changes"]
    } == OLD_PROCEDURES | set(HAND_WRITTEN)
    assert all(a["classification"] == "drop" and a["destructive"] for a in pruned)
    # A hand-written procedure, in ``_`` or an item schema, is listed under Prune.
    summary = preview.summary()
    prune = summary[summary.index("  Prune\n") : summary.index("  Create\n")]
    assert "procedures, definition only\n" in prune
    for name in HAND_WRITTEN:
        assert f"      {name}\n" in prune


@weaver_test()
def test_the_catalogue_item_prunes_no_procedure_in_a_shared_warehouse(tmp_path):
    """The catalogue item declares none, so another item's in ``_`` are spared."""

    from factories import bound_target, target_inventory

    from weaver.build_bundle.prune import warehouse_prune_stage

    repository = _before(tmp_path)
    stage = warehouse_prune_stage(
        repository,
        set(),
        item=BUILTIN_ITEM,
        target=bound_target(
            kind="warehouse",
            item_id="Weaver_Control",
            logical_item_name=BUILTIN_ITEM.item_name,
            logical_item_type="Warehouse",
        ),
        inventory=target_inventory(
            kind="warehouse",
            target_name="Weaver_Control",
            procedures=tuple(sorted(OLD_PROCEDURES | set(HAND_WRITTEN))),
        ),
    )

    kinds = [] if stage is None else [a.kind for b in stage.batches for a in b.actions]
    assert "prune_procedure" not in kinds


@weaver_test()
def test_a_procedure_in_an_engine_schema_is_outside_the_prune_scope():
    """The inventory, which bounds prune, never offers ``dbo`` or ``sys``."""

    from factories import bound_target

    from weaver.build_bundle.prune import read_warehouse_inventory

    class Warehouse:
        OBJECTS = [
            {"schema_name": "dbo", "object_name": "Housekeeping", "object_type": "P "},
            {"schema_name": "sys", "object_name": "Engine", "object_type": "P "},
            {"schema_name": "_", "object_name": "RefreshCache", "object_type": "P "},
        ]

        def query(self, statement: str):
            if "sys.schemas" in statement:
                return [{"name": "dbo"}, {"name": "sys"}, {"name": "_"}]
            return self.OBJECTS

    seen = read_warehouse_inventory(
        bound_target(
            kind="warehouse",
            item_id=PHYSICAL,
            logical_item_name="Reporting",
            logical_item_type="Warehouse",
        ),
        sql=Warehouse(),
    )

    assert seen.procedures == ("_.RefreshCache",)


#: Hand-written names a Warehouse accepts that reduce to one readable slug, or
#: hold characters no payload filename may.
AWKWARD = (
    "_.My Proc",
    "_.My-Proc",
    "_.A:B",
    "_.A-B",
    'Sales.Odd\\..\\*?<>|"Name',
    "Sales.Odd----Name",
    "Sales.Bracket]Name",
)


def _awkward_stage(tmp_path: Path):
    from factories import bound_target, target_inventory

    from weaver.build_bundle.prune import warehouse_prune_stage

    return warehouse_prune_stage(
        _before(tmp_path),
        set(),
        item=item_id(WAREHOUSE),
        target=bound_target(
            kind="warehouse",
            item_id=PHYSICAL,
            logical_item_name="Reporting",
            logical_item_type="Warehouse",
        ),
        inventory=target_inventory(
            kind="warehouse",
            target_name=PHYSICAL,
            schemas=("Sales", "_"),
            procedures=AWKWARD,
        ),
    )


@weaver_test()
def test_procedures_whose_names_share_a_slug_keep_distinct_actions_and_payloads(
    tmp_path,
):
    import re

    stage = _awkward_stage(tmp_path)
    actions = [
        a for b in stage.batches for a in b.actions if a.kind == "prune_procedure"
    ]

    assert len(actions) == len(AWKWARD)
    assert len({a.id for a in actions}) == len(AWKWARD)
    assert len({a.payload for a in actions}) == len(AWKWARD)
    for action in actions:
        assert re.fullmatch(r"[A-Za-z0-9._-]+", action.payload), action.payload
        assert ".." not in action.payload


@weaver_test()
def test_a_pruned_procedures_statement_quotes_its_exact_name(tmp_path):
    stage = _awkward_stage(tmp_path)
    statements = {
        stage.payloads[a.payload].decode("utf-8").strip()
        for b in stage.batches
        for a in b.actions
        if a.kind == "prune_procedure"
    }

    assert statements == {
        "drop procedure if exists [_].[My Proc];",
        "drop procedure if exists [_].[My-Proc];",
        "drop procedure if exists [_].[A:B];",
        "drop procedure if exists [_].[A-B];",
        'drop procedure if exists [Sales].[Odd\\..\\*?<>|"Name];',
        "drop procedure if exists [Sales].[Odd----Name];",
        "drop procedure if exists [Sales].[Bracket]]Name];",
    }


@weaver_test()
def test_a_schema_prune_waits_for_the_runtime_procedures_removed_from_it(tmp_path):
    """A Warehouse refuses to drop a schema that still holds a procedure."""

    bundle, _preview = _plan(
        _after(tmp_path),
        tmp_path,
        installed=_before(tmp_path),
        catalogue_from=_before(tmp_path / "claims"),
        schemas=("Legacy",),
    )
    actions = {action.id: action for _s, _b, action in bundle.plan.actions()}
    removals = {i for i, a in actions.items() if a.kind == "drop_procedure"}
    (schema,) = [a for a in actions.values() if a.kind == "prune_schema"]

    assert removals
    assert removals <= set(schema.depends_on)
