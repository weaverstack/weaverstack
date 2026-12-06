"""A Python document signs its own file, and an older catalogue upgrades in place.

Before 0.12 a Python document's signature also covered the in-item ``lib/``
helpers it imported, so one helper edit rebuilt every importer and everything
beneath it. Each helper is already a runtime artefact signed by its own bytes,
so a document now signs its own file only, and a changed helper reaches its
importers by impact instead.

A catalogue built before then holds the combined values. The claims here are
about the Build that meets one: an unchanged estate plans no physical work and
rewrites the rows, a dry run shows nothing changed, and after it a helper edit
rebuilds its importers by impact, as the combined signature did.

The combined values below are what 0.11 recorded for this exact fixture,
computed by that release's own code. They are the oracle, so the fixture's text
is spelled out here rather than borrowed from a shared factory that could change.

Pure Python, through the planner a Build runs and the preview a dry run prints.
"""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

from factories import (
    ITEM,
    FixtureInventory,
    _write,
    built_catalogue,
    item_bindings,
    item_id,
    plan_actions,
)
from support.bundles import build_metadata
from support.mirror_lineage import as_mirror_commits
from support.weaver_test import weaver_test
from support.workspaces import WORKSPACE

from weaver.build_bundle import BuildState, WarehouseBinding, generate_item_build_bundle
from weaver.build_bundle.shortcuts import ResolvedShortcutSource
from weaver.catalogue.state import Catalogue
from weaver.catalogue.tables import MIRROR, STANDARD_SURFACE_TABLES
from weaver.declaration import parse_item_repository
from weaver.declaration.model import WeaverDocumentId
from weaver.etl import ETL_SCHEMA
from weaver.locations import Location
from weaver.signatures import implementation_signature
from weaver.store import FilesystemStore
from weaver.targets import ItemRef

TARGET = "Sales_LH"

CUSTOMER = '''"""
Table ID: DWG.Customer
Description: Customers.
Lineage: A source system.
Primary key: CustomerId
Schema:
  CustomerId: string
"""
from lib.dates import parse
from weaver import Table

class DWG__Customer(Table):
    def read(self):
        return [], []
'''

SUMMARY = '''"""
Table ID: DWG.Summary
Description: One row per customer.
Lineage: Customers.
Primary key: CustomerId
Schema:
  CustomerId: string
"""
from lib.checks import nonempty
from Tables.DWG__Customer import DWG__Customer
from weaver import Table

class DWG__Summary(Table):
    def read(self):
        return DWG__Customer(self).dataframe(), []
'''

REGION = '''"""
Table ID: DWG.Region
Description: Sales regions.
Lineage: A source system.
Primary key: RegionId
Schema:
  RegionId: string
"""
from weaver import Table

class DWG__Region(Table):
    def read(self):
        return [], []
'''

CUSTOMER_CHECK = '''"""
Test ID: DWG.CustomerCheck
Description: Every customer is summarised.
Primary key: CustomerId
"""
from lib.checks import nonempty
from Tables.DWG__Customer import DWG__Customer
from weaver import Test

class DWG__CustomerCheck(Test):
    def expected(self):
        return None

    def actual(self):
        return DWG__Customer(self).dataframe()
'''

DATES = "def parse(value):\n    return value\n"
CHECKS = "from .dates import parse\n\n\ndef nonempty(rows):\n    return bool(rows)\n"
UNUSED = "VALUE = 1\n"

FILES = {
    f"{ITEM}/schemas/DWG.yml": "Schema ID: DWG\nDescription: DWG objects.\n",
    f"{ITEM}/Tables/DWG__Customer.py": CUSTOMER,
    f"{ITEM}/Tables/DWG__Summary.py": SUMMARY,
    f"{ITEM}/Tables/DWG__Region.py": REGION,
    f"{ITEM}/tests/DWG__CustomerCheck.py": CUSTOMER_CHECK,
    f"{ITEM}/lib/dates.py": DATES,
    f"{ITEM}/lib/checks.py": CHECKS,
    f"{ITEM}/lib/unused.py": UNUSED,
}

#: What 0.11 recorded as each document's signature: its own file and every
#: helper it reaches through imports. ``DWG.Region`` imports none, so 0.11
#: signed its own file, as this version does.
SIGNED_BY_0_11 = {
    "Lakehouse/Sales/Tables/DWG.Customer": "6548ad2530d2d1b9392d8b4ed07d3a5328650c643e8f36c29ea004b8ae2c95db",
    "Lakehouse/Sales/Tables/DWG.Summary": "95ebdc2f911a2290fda24c38b8b16eaea423e388936c63e4685d7e25d765d60b",
    "Lakehouse/Sales/DWG.CustomerCheck": "1d7de3fc7240c1c66f0f13fcb055d305c87e7052383e5b0a33e06096fc9a3c49",
}

CUSTOMER_ID = WeaverDocumentId.parse("Lakehouse/Sales/Tables/DWG.Customer")
SUMMARY_ID = WeaverDocumentId.parse("Lakehouse/Sales/Tables/DWG.Summary")
REGION_ID = WeaverDocumentId.parse("Lakehouse/Sales/Tables/DWG.Region")
DATES_MODULE = "Lakehouse/Sales/file:_/Load/lib/dates.py"
CHECK_MODULE = "Lakehouse/Sales/file:_/Load/tests/DWG__CustomerCheck.py"

RUNTIME_SOURCES = {
    table.name: ResolvedShortcutSource(
        workspace_id="ws-1",
        item_id="item-1",
        item_name="Weaver_Control",
        path=f"Tables/_/{table.name}",
    )
    for table in STANDARD_SURFACE_TABLES
}


# --- the estate ---------------------------------------------------------------


def estate(root: Path, **edits: str):
    """The project, with any file replaced: ``edits`` maps a path to its text."""

    for relative, text in FILES.items():
        _write(root, relative, edits.get(relative, text))
    return parse_item_repository(Location(str(root)))


def _bindings():
    return item_bindings((ITEM, TARGET))


def _inventories(repository):
    bound = _bindings().entries[0].to_bound_target()
    return {
        item_id(ITEM): replace(
            FixtureInventory.from_repository(
                repository,
                item=ITEM,
                target_id=bound.id,
                kind="lakehouse",
                target_name=TARGET,
            ),
            runtime_references=tuple(table.name for table in STANDARD_SURFACE_TABLES),
        )
    }


def built_by_0_11(repository) -> Catalogue:
    """The catalogue 0.11 left after building ``repository``.

    It differs from what this version records only where a document's signature
    covered its helpers: the source signature there, and the physical one salted
    from it. A deployed module was signed by its own bytes then too, and may
    share its document's physical signature, so its rows are left as they are.
    """

    older = {}
    for text, signature in SIGNED_BY_0_11.items():
        source = repository.source_documents[WeaverDocumentId.parse(text)]
        older[source.source_hash] = signature
        older[source.physical_signature] = implementation_signature(
            signature, source.implementation_version
        )
    current = built_catalogue(repository, _bindings())
    return Catalogue(
        rows={
            item: {
                name: tuple(
                    row
                    if "signature" not in row
                    or str(row.get("schema_name")).startswith(f"{ETL_SCHEMA}/")
                    else {
                        **row,
                        "signature": older.get(row["signature"], row["signature"]),
                    }
                    for row in rows
                )
                for name, rows in tables.items()
            }
            for item, tables in current.rows.items()
        },
        materialised=current.materialised,
    )


def build(repository, tmp_path: Path, *, catalogue, installed=None):
    """One Build plan of ``repository`` over a target ``installed`` left."""

    return generate_item_build_bundle(
        repository,
        bindings=_bindings(),
        output=Location(str(tmp_path / "bundle")),
        store=FilesystemStore(),
        target_inventories=_inventories(installed or repository),
        catalogue=catalogue,
        catalogue_binding=WarehouseBinding(
            ItemRef("Weaver_Control"), workspace_name=WORKSPACE
        ),
        shortcut_sources=RUNTIME_SOURCES,
    )


def selected(bundle) -> list[str]:
    return [
        str(identity)
        for identity in build_metadata(bundle.plan).selection.selected_for_build
    ]


def actions(bundle) -> list[str]:
    """Every action but the completion gate a plan always closes with."""

    return [
        action.id
        for action in plan_actions(bundle)
        if action.executor != "completion_gate"
    ]


def rewritten_table(statement: str) -> str:
    """The catalogue table an upgrade statement rewrites."""

    return re.search(r"FROM \[_\]\.\[(\w+)\] AS \[t\]", statement).group(1)


def statements(bundle, action_id: str) -> list[str]:
    import json

    (action,) = [a for a in plan_actions(bundle) if a.id == action_id]
    content = FilesystemStore().read(bundle.location.join(*action.payload.split("/")))
    return json.loads(content.decode("utf-8"))


# --- the signature ------------------------------------------------------------


@weaver_test()
def test_the_recognised_form_is_what_0_11_recorded(tmp_path):
    from weaver.build_bundle.legacy_signatures import legacy_python_signatures

    repository = estate(tmp_path / "repo")

    assert {
        str(identity): signature
        for identity, signature in legacy_python_signatures(repository).items()
    } == SIGNED_BY_0_11


@weaver_test()
def test_the_recognised_form_follows_imports_and_ignores_unimported_helpers(
    tmp_path,
):
    from weaver.build_bundle.legacy_signatures import legacy_python_signatures

    before = legacy_python_signatures(estate(tmp_path / "before"))
    unused = legacy_python_signatures(
        estate(tmp_path / "unused", **{f"{ITEM}/lib/unused.py": "VALUE = 2\n"})
    )
    # Summary reaches dates only through checks.
    dates = legacy_python_signatures(
        estate(tmp_path / "dates", **{f"{ITEM}/lib/dates.py": DATES + "# revised\n"})
    )

    assert unused == before
    assert dates[SUMMARY_ID] != before[SUMMARY_ID]
    assert dates[CUSTOMER_ID] != before[CUSTOMER_ID]


# --- an estate 0.11 built -----------------------------------------------------


@weaver_test()
def test_an_unchanged_estate_built_by_0_11_upgrades_with_no_physical_work(tmp_path):
    repository = estate(tmp_path / "repo")

    bundle = build(repository, tmp_path, catalogue=built_by_0_11(repository))

    selection = build_metadata(bundle.plan).selection
    assert selection.impact.changed == () and selection.impact.new == ()
    assert selected(bundle) == []
    assert actions(bundle) == ["upgrade-catalogue"]


@weaver_test()
def test_the_upgrade_rewrites_every_row_that_held_a_combined_signature(tmp_path):
    from weaver.build_bundle.legacy_signatures import upgrade_legacy_signatures

    repository = estate(tmp_path / "repo")
    older = built_by_0_11(repository)

    upgraded, rewritten = upgrade_legacy_signatures(
        older, repository, items=[item_id(ITEM)]
    )

    assert upgraded.rows == built_catalogue(repository, _bindings()).rows
    tables = {rewritten_table(statement) for statement in rewritten}
    assert tables == {
        name
        for name in (
            "Registry",
            "TableDictionary",
            "KeyDictionary",
            "TestDictionary",
            "Dependency",
        )
    }


@weaver_test()
def test_each_table_rewrites_only_rows_still_holding_the_combined_value(tmp_path):
    repository = estate(tmp_path / "repo")

    bundle = build(repository, tmp_path, catalogue=built_by_0_11(repository))
    by_table = {
        rewritten_table(statement): statement
        for statement in statements(bundle, "upgrade-catalogue")
    }

    def rewrites(table: str, text: str, *, physical: bool) -> bool:
        source = repository.source_documents[WeaverDocumentId.parse(text)]
        old, new = SIGNED_BY_0_11[text], source.source_hash
        if physical:
            old = implementation_signature(old, source.implementation_version)
            new = source.physical_signature
        statement = by_table[table]
        return f"(N'{old}', N'{new}')" in statement

    customer, summary, check = SIGNED_BY_0_11
    assert rewrites("Registry", customer, physical=True)
    assert rewrites("Registry", summary, physical=True)
    assert rewrites("TableDictionary", summary, physical=True)
    assert rewrites("TestDictionary", check, physical=False)
    assert rewrites("Dependency", summary, physical=False)
    assert rewrites("Dependency", check, physical=False)
    region = repository.source_documents[REGION_ID]
    assert not any(
        region.source_hash in sql or region.physical_signature in sql
        for sql in by_table.values()
    )
    assert all(
        "WHERE [t].[Item type] = N'Lakehouse' AND [t].[Item name] = N'Sales'" in sql
        for sql in by_table.values()
    )


@weaver_test()
def test_a_dry_run_shows_the_upgraded_estate_as_unchanged(tmp_path):
    from weaver.build_bundle.preview import preview_build

    repository = estate(tmp_path / "repo")
    catalogue = built_by_0_11(repository)
    bundle = build(repository, tmp_path, catalogue=catalogue)

    preview = preview_build(
        bundle,
        repository=repository,
        bindings=_bindings(),
        state=BuildState(
            catalogue=catalogue, target_inventories=_inventories(repository)
        ),
    )
    mapping = preview.to_mapping()

    assert {o["classification"] for o in mapping["objects"]} == {"unchanged"}
    assert mapping["validation_definitions"] == {"publish": [], "remove": []}
    assert not mapping["certification"]["publish_after_success"]
    assert not mapping["destructive"]
    assert "No changes to the project's objects." in preview.summary()


@weaver_test()
def test_a_mirror_of_an_0_11_catalogue_upgrades_and_stays_borrowed(tmp_path):
    """A fork copies 0.11's rows as they were; the first Build upgrades them."""

    repository = estate(tmp_path / "repo")
    older = built_by_0_11(repository)
    item = item_id(ITEM)
    rows = {each: dict(tables) for each, tables in older.rows.items()}
    rows[item][MIRROR.name] = tuple(
        {
            "item_type": item.item_type,
            "item_name": item.item_name,
            "schema_name": f"Tables/{identity.object_id.schema}",
            "object_name": identity.object_id.object,
            "source_workspace_name": WORKSPACE,
            "source_target_name": "Sales",
            "source_schema_name": identity.object_id.schema,
            "source_object_name": identity.object_id.object,
            "physical_type": "table",
        }
        for identity in (CUSTOMER_ID, SUMMARY_ID, REGION_ID)
    )
    mirrored = as_mirror_commits(
        Catalogue(rows=rows, materialised=older.materialised | {MIRROR.name}),
        source_workspace="6f9619ff-8b86-d011-b42d-00c04fc964ff",
    )

    bundle = build(repository, tmp_path, catalogue=mirrored)

    assert selected(bundle) == []
    assert actions(bundle) == ["upgrade-catalogue"]
    customer = repository.source_documents[CUSTOMER_ID]
    registry = next(
        sql
        for sql in statements(bundle, "upgrade-catalogue")
        if rewritten_table(sql) == "Registry"
    )
    assert f", N'{customer.physical_signature}')" in registry


@weaver_test()
def test_a_helper_edited_since_the_0_11_build_rebuilds_its_importers_once(tmp_path):
    """The stored value matches neither form, so it is a real change."""

    installed = estate(tmp_path / "installed")
    edited = estate(
        tmp_path / "edited", **{f"{ITEM}/lib/dates.py": DATES + "# revised\n"}
    )

    first = build(
        edited,
        tmp_path / "first",
        catalogue=built_by_0_11(installed),
        installed=installed,
    )
    second = build(
        edited,
        tmp_path / "second",
        catalogue=built_catalogue(edited, _bindings()),
    )

    impact = build_metadata(first.plan).selection.impact
    assert {str(identity) for identity in impact.changed} == {
        str(CUSTOMER_ID),
        str(SUMMARY_ID),
        DATES_MODULE,
    }
    assert REGION_ID not in set(build_metadata(first.plan).selection.selected_for_build)
    assert DATES_MODULE in selected(first)
    assert actions(second) == []


# --- after the upgrade --------------------------------------------------------


@weaver_test()
def test_after_the_upgrade_a_helper_edit_rebuilds_its_importers_by_impact(tmp_path):
    """The helper changed, not the documents: each importer is rebuilt by impact."""

    installed = estate(tmp_path / "installed")
    edited = estate(
        tmp_path / "edited", **{f"{ITEM}/lib/dates.py": DATES + "# revised\n"}
    )

    bundle = build(
        edited,
        tmp_path,
        catalogue=built_catalogue(installed, _bindings()),
        installed=installed,
    )

    selection = build_metadata(bundle.plan).selection
    assert [str(identity) for identity in selection.impact.changed] == [DATES_MODULE]
    # Summary and the Test reach dates only through checks.
    assert {str(identity) for identity in selection.impact.imported} == {
        str(CUSTOMER_ID),
        str(SUMMARY_ID),
        CHECK_MODULE,
    }
    assert set(selected(bundle)) == {
        str(CUSTOMER_ID),
        str(SUMMARY_ID),
        CHECK_MODULE,
        DATES_MODULE,
    }
    assert selection.cause(CUSTOMER_ID) == "imports lib/dates.py, which changed"
    assert selection.cause(SUMMARY_ID) == (
        "imports lib/dates.py, which changed, through lib/checks.py"
    )


def _test_status(bundle, repository) -> list[dict]:
    """The TestStatus rows this Build sets Pending before its physical work."""

    from weaver.build_bundle.runtime_tables import runtime_state_establishment

    return [
        row
        for established in runtime_state_establishment(
            repository,
            items=[item_id(ITEM)],
            selected_for_build=build_metadata(bundle.plan).selection.selected_for_build,
        )
        if established.table == "TestStatus"
        for row in established.rows
    ]


@weaver_test()
def test_a_helper_edit_resets_an_importing_validations_status(tmp_path):
    """Its module is redeployed, as when 0.11 signed the helper into it."""

    installed = estate(tmp_path / "installed")
    edited = estate(
        tmp_path / "edited", **{f"{ITEM}/lib/checks.py": CHECKS + "# revised\n"}
    )

    bundle = build(
        edited,
        tmp_path,
        catalogue=built_catalogue(installed, _bindings()),
        installed=installed,
    )

    assert CHECK_MODULE in selected(bundle)
    assert [
        (row["schema_name"], row["object_name"], row["result"])
        for row in _test_status(bundle, edited)
    ] == [("DWG", "CustomerCheck", "pending")]


@weaver_test()
def test_a_cut_on_the_helper_leaves_an_importing_validations_status(tmp_path):
    from weaver.build_bundle.directives import BuildRequest, resolve

    installed = estate(tmp_path / "installed")
    edited = estate(
        tmp_path / "edited", **{f"{ITEM}/lib/checks.py": CHECKS + "# revised\n"}
    )

    bundle = generate_item_build_bundle(
        edited,
        bindings=_bindings(),
        output=Location(str(tmp_path / "bundle")),
        store=FilesystemStore(),
        target_inventories=_inventories(installed),
        catalogue=built_catalogue(installed, _bindings()),
        catalogue_binding=WarehouseBinding(
            ItemRef("Weaver_Control"), workspace_name=WORKSPACE
        ),
        shortcut_sources=RUNTIME_SOURCES,
        directives=resolve(
            BuildRequest.of(no_impact=[r"lib/checks\.py"]),
            repository=edited,
            by_item=_bindings().by_item,
        ),
    )

    assert selected(bundle) == ["Lakehouse/Sales/file:_/Load/lib/checks.py"]
    assert _test_status(bundle, edited) == []


@weaver_test()
def test_an_edit_to_the_document_itself_rebuilds_it_and_what_reads_it(tmp_path):
    installed = estate(tmp_path / "installed")
    edited = estate(
        tmp_path / "edited",
        **{f"{ITEM}/Tables/DWG__Customer.py": CUSTOMER + "# revised\n"},
    )

    bundle = build(
        edited,
        tmp_path,
        catalogue=built_catalogue(installed, _bindings()),
        installed=installed,
    )

    selection = build_metadata(bundle.plan).selection
    assert CUSTOMER_ID in selection.impact.changed
    assert SUMMARY_ID in selection.impact.impacted_descendants
    assert {CUSTOMER_ID, SUMMARY_ID} <= set(selection.selected_for_drop)
    assert REGION_ID not in set(selection.selected_for_build)


@weaver_test()
def test_a_document_importing_no_helper_has_one_signature_in_both_forms(tmp_path):
    from weaver.build_bundle.legacy_signatures import legacy_python_signatures

    repository = estate(tmp_path / "repo")

    assert REGION_ID not in legacy_python_signatures(repository)
    bundle = build(
        repository, tmp_path, catalogue=built_catalogue(repository, _bindings())
    )
    assert actions(bundle) == []
