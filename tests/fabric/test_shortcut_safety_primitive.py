"""What a destructive operation may do to what a shortcut points at.

The invariant these tests hold, which blocks a release:

    Binding, unbinding, pruning, dropping, rebuilding and wiping may alter the
    local shortcut, but must never mutate or delete the referenced object.

It needs Fabric, because it is a claim about OneLake rather than about Weaver's
decisions. A shortcut is a read-write window into the item it points at: writing
beneath one lands in that item, and so does deleting. Removing the shortcut root
is safe, whether through the shortcut API, by deleting its path or a directory
above it, or by dropping a table shortcut in Spark, and these tests hold Weaver
to touching only that.

The source is read directly in the external workspace afterwards rather than
through the local shortcut, because a removed shortcut reports an absent source
and a present one alike.
"""

from __future__ import annotations

import pytest
from support import external_estate
from support.weaver_test import weaver_test

from weaver.targets import DeltaTarget, FolderTarget, ItemRef

#: Where these tests put their shortcuts. A schema of their own, so anything an
#: interrupted run leaves behind is recognisable rather than looking declared,
#: and one per test, because removing a shortcut leaves its directory behind and
#: a later schema shortcut of that name would find the path occupied.
PROBE_ROOT = "ShortcutProbe"


@pytest.fixture
def probe(
    rest_session, fabric_workspace, fabric_target_lakehouse, external_source, request
):
    """The destination Lakehouse, and the shortcuts one test made in it.

    Every shortcut is removed afterwards through the workspace. Deleting anything
    inside one would reach the item it points at. The directories a test made
    are removed after its shortcuts.
    """

    resolver = rest_session.resolver(fabric_workspace)
    store = rest_session.transport_store(fabric_workspace)
    target = ItemRef(fabric_target_lakehouse.name)
    made: list[tuple[str, str]] = []
    directories: list[str] = []

    class Probe:
        workspace = fabric_workspace
        source = external_source
        session = rest_session
        #: This test's own schema, so one test's residue cannot occupy another's
        #: path.
        schema = f"{PROBE_ROOT}{abs(hash(request.node.name)) % 10000:04d}"

        def __init__(self) -> None:
            self.resolver = resolver
            self.store = store
            self.target = target

        def create(self, *, path: str, name: str, source_path: str) -> dict:
            """One shortcut, through the product path the installer uses."""

            made.append((path, name))
            return resolver.submit_onelake_shortcuts(
                target,
                [
                    {
                        "path": path,
                        "name": name,
                        "source": external_source.item,
                        "source_kind": None,
                        "source_path": source_path,
                    }
                ],
            ).created[0]

        def local(self, relative: str):
            return resolver.lakehouse(target) / relative

        def directory(self, relative: str) -> None:
            """A local directory this test owns, removed after its shortcuts."""

            directories.append(relative)
            store.make_directory(self.local(relative))

        def shortcuts(self) -> set[str]:
            return {
                f"{shortcut.path}/{shortcut.name}"
                for shortcut in resolver.onelake_shortcuts(target)
            }

    try:
        yield Probe()
    finally:
        for path, name in made:
            try:
                resolver.remove_onelake_shortcut(target, path=path, name=name)
            except Exception as exc:  # cleanup must not mask a failure
                print(f"warning: could not remove shortcut {path}/{name}: {exc}")
        for relative in reversed(directories):
            try:
                if store.exists(resolver.lakehouse(target) / relative):
                    store.delete(resolver.lakehouse(target) / relative, recursive=True)
            except Exception as exc:  # cleanup must not mask a failure
                print(f"warning: could not remove directory {relative}: {exc}")


def _source_tables(probe) -> set[str]:
    return {
        entry.location.name
        for entry in probe.store.list(
            probe.source.location(f"Tables/{external_estate.SCHEMA}")
        )
    }


@weaver_test(remote=True, resources={"rest", "onelake"})
def test_a_table_shortcut_reaches_another_workspace(probe):
    """A direct shortcut may point outside the workspace the build is bound to."""

    made = probe.create(
        path=f"Tables/{probe.schema}",
        name="Customer",
        source_path=external_estate.table_path("Customer"),
    )

    # Returned at all means the batch settled: bulk creation is long-running and
    # the outcome is read after the operation, not from the accepting response.
    assert made["path"] == f"Tables/{probe.schema}/Customer"
    assert f"Tables/{probe.schema}/Customer" in probe.shortcuts()
    assert probe.store.exists(probe.local(f"Tables/{probe.schema}/Customer/_delta_log"))


@weaver_test(remote=True, resources={"rest", "onelake"})
def test_a_schema_shortcut_presents_the_source_namespace(probe):
    """Created directly under ``Tables`` and named for the schema it presents.

    Its contents are the source item's, and they are dynamic: nothing here
    declares them and no rebuild is needed for them to change.
    """

    probe.create(
        path="Tables",
        name=probe.schema,
        source_path=f"Tables/{external_estate.SCHEMA}",
    )

    assert f"Tables/{probe.schema}" in probe.shortcuts()
    seen = {
        entry.location.name
        for entry in probe.store.list(probe.local(f"Tables/{probe.schema}"))
    }
    assert set(external_estate.TABLES) <= seen


@weaver_test(remote=True, resources={"rest", "onelake"})
def test_a_folder_shortcut_reads_the_external_sentinel(probe):
    probe.create(
        path="Files",
        name=probe.schema,
        source_path=f"Files/{external_estate.SCHEMA}",
    )

    read = probe.store.read(probe.local(f"Files/{probe.schema}/{external_estate.FILE}"))
    assert read == external_estate.FILE_BYTES


@weaver_test(remote=True, resources={"rest", "onelake"})
def test_removing_a_shortcut_leaves_the_source_alone(probe):
    """The local name goes; the data belongs to the item that produced it."""

    before = _source_tables(probe)
    probe.create(
        path=f"Tables/{probe.schema}",
        name="Customer",
        source_path=external_estate.table_path("Customer"),
    )
    probe.resolver.remove_onelake_shortcut(
        probe.target, path=f"Tables/{probe.schema}", name="Customer"
    )

    assert f"Tables/{probe.schema}/Customer" not in probe.shortcuts()
    assert _source_tables(probe) == before
    assert probe.store.exists(probe.source.table("Customer"))


@weaver_test(remote=True, resources={"rest", "onelake"})
def test_a_wipe_removes_the_shortcut_and_not_what_it_points_at(probe):
    """:mod:`weaver.physical_wipe` removes shortcuts through the workspace.

    The pointers are taken away before storage is swept. The sweep deletes whole
    entries of each area, which would remove only a shortcut beneath them, and
    the source is read afterwards to show it is as it was.
    """

    from weaver.physical_wipe import wipe_delta_target, wipe_folder_target

    before_tables = _source_tables(probe)
    before_bytes = probe.store.read(probe.source.file())

    probe.create(
        path=f"Tables/{probe.schema}",
        name="Customer",
        source_path=external_estate.table_path("Customer"),
    )
    probe.create(
        path="Tables",
        name=f"{probe.schema}Schema",
        source_path=f"Tables/{external_estate.SCHEMA}",
    )
    probe.create(
        path="Files",
        name=probe.schema,
        source_path=f"Files/{external_estate.SCHEMA}",
    )

    wipe_delta_target(
        DeltaTarget(lakehouse=probe.target),
        probe.workspace,
        store=probe.store,
        session=probe.session,
    )
    wipe_folder_target(
        FolderTarget(lakehouse=probe.target),
        probe.workspace,
        store=probe.store,
        session=probe.session,
    )

    assert not probe.shortcuts()
    # Read in the external workspace, not through the shortcut that is now gone.
    assert _source_tables(probe) == before_tables
    assert probe.store.read(probe.source.file()) == before_bytes


# --- what a Build prune removes ----------------------------------------------


def _source_contents(probe) -> dict[str, int | None]:
    """Every file the shortcuts point at, with its size, read in the source."""

    contents = {}
    for relative in (
        external_estate.table_path("Customer"),
        f"Files/{external_estate.SCHEMA}",
    ):
        root = probe.source.location(relative)
        prefix = root.value.rstrip("/") + "/"
        for entry in probe.store.list(root, recursive=True):
            if not entry.is_directory:
                contents[relative + "/" + entry.location.value[len(prefix) :]] = (
                    entry.size
                )
    return contents


def _await_gone(probe, shortcuts: set[str]) -> set[str]:
    """The shortcuts still listed once Fabric stops listing them, or at 180s."""

    import time

    deadline = time.monotonic() + 180
    while (left := shortcuts & probe.shortcuts()) and time.monotonic() < deadline:
        time.sleep(5)
    return left


@weaver_test(remote=True, resources={"rest", "onelake", "livy"})
def test_a_build_prune_removes_shortcuts_and_not_what_they_point_at(
    probe, weaver_session
):
    """Prune deletes a shortcut's path, and OneLake removes only the shortcut.

    The plan is the Build's own: the Lakehouse inventory read from Fabric, kept
    to this test's schemas, and the prune rendered from it. Each action then
    runs through the installer against the real Lakehouse: a Folder shortcut
    and two Files schemas holding one go as recursive directory deletes, a table
    shortcut as ``DROP TABLE``, and a schema holding one as ``DROP SCHEMA ...
    CASCADE``. None of them goes through the shortcut API. The source is read
    in its own workspace afterwards, file by file.
    """

    from dataclasses import replace

    from weaver.build_bundle import execute_install_action
    from weaver.build_bundle.effects import (
        AREA_WITH_SOME_SHORTCUTS,
        DATA_LOST,
        SHORTCUT_ONLY,
        WITH_SHORTCUTS,
    )
    from weaver.build_bundle.executors.base import InstallationContext
    from weaver.build_bundle.installer import MutationBindings
    from weaver.build_bundle.prune import (
        _Managed,
        read_lakehouse_inventory,
        render_lakehouse_inventory_prune,
    )
    from weaver.dry_run import PRUNED
    from weaver.mutation.targets import BoundTarget

    schema = probe.schema
    kept, gone, mixed, dropped = (
        f"{schema}Kept",
        f"{schema}Gone",
        f"{schema}Mixed",
        f"{schema}Drop",
    )
    folder = f"Files/{external_estate.SCHEMA}"
    customer = external_estate.table_path("Customer")
    before = _source_contents(probe)
    assert before, "the external source holds nothing to protect"
    before_bytes = probe.store.read(probe.source.file())

    # A Folder shortcut in a managed Files schema, a Files schema holding only a
    # shortcut, and one holding a shortcut beside an owned Folder.
    for area in (kept, gone, mixed):
        probe.directory(f"Files/{area}")
        probe.create(path=f"Files/{area}", name="Pointer", source_path=folder)
    probe.store.write(probe.local(f"Files/{mixed}/Owned/owned.txt"), b"owned\n")
    # A table shortcut in a managed schema, and one in a schema nothing declares.
    for area in (schema, dropped):
        probe.directory(f"Tables/{area}")
        probe.create(path=f"Tables/{area}", name="Customer", source_path=customer)
    made = {
        f"Files/{kept}/Pointer",
        f"Files/{gone}/Pointer",
        f"Files/{mixed}/Pointer",
        f"Tables/{schema}/Customer",
        f"Tables/{dropped}/Customer",
    }
    assert made <= probe.shortcuts()

    # Fabric discovers a table shortcut asynchronously, and a DROP TABLE IF
    # EXISTS before it has would pass by removing nothing.
    destination = probe.resolver.spark_destination(probe.target)
    seen = _read(
        weaver_session,
        probe.workspace,
        {
            area: f"SELECT count(*) AS n FROM {destination.qualify(area, 'Customer')}"
            for area in (schema, dropped)
        },
    )
    rows = len(external_estate.TABLES["Customer"][1])
    assert {area: result[0]["n"] for area, result in seen.items()} == {
        schema: rows,
        dropped: rows,
    }

    bound = BoundTarget(
        id="probe",
        kind="lakehouse",
        item_id=probe.target.name,
        workspace_name=probe.workspace.workspace,
        logical_item_type="Lakehouse",
        logical_item_name="Probe",
    )
    read = read_lakehouse_inventory(bound, resolver=probe.resolver, store=probe.store)
    ours = {area.casefold() for area in (schema, kept, gone, mixed, dropped)}

    def mine(names):
        return tuple(n for n in names if n.split(".", 1)[0].casefold() in ours)

    # Kept to this test's schemas: the Lakehouse is shared, and a prune of the
    # rest of it is not this test's to run.
    inventory = replace(
        read,
        schemas=tuple(s for s in read.schemas if s.casefold() in ours),
        folder_schemas=tuple(s for s in read.folder_schemas if s.casefold() in ours),
        folders=mine(read.folders),
        tables=mine(read.tables),
        views=(),
        files=(),
        procedures=(),
        runtime_references=(),
        shortcut_tables=mine(read.shortcut_tables),
        shortcut_folders=mine(read.shortcut_folders),
    )
    assert set(inventory.shortcut_tables) == {
        f"{schema}.Customer",
        f"{dropped}.Customer",
    }
    assert set(inventory.shortcut_folders) == {
        f"{kept}.Pointer",
        f"{gone}.Pointer",
        f"{mixed}.Pointer",
    }

    payloads: dict[str, bytes] = {}
    effects: list = []
    actions, _changes = render_lakehouse_inventory_prune(
        bound,
        inventory,
        _Managed(
            schemas=frozenset({schema.casefold()}),
            folder_schemas=frozenset({kept.casefold()}),
            folders=frozenset(),
            tables=frozenset(),
            views=frozenset(),
            declared_objects=frozenset(),
        ),
        payloads,
        effects=effects,
    )
    planned = {(a.kind, a.resource_node_id or a.payload) for a in actions}
    assert {kind for kind, _ in planned} == {
        "prune_folder",
        "prune_table",
        "prune_schema",
    }
    assert {node for kind, node in planned if kind == "prune_folder"} == {
        f"folder:{kept}.Pointer",
        f"folder:{gone}",
        f"folder:{mixed}",
    }
    said = {}
    for effect in effects:
        said.setdefault((effect.consequence, effect.kind, effect.detail), set()).add(
            effect.name
        )
    assert said == {
        (PRUNED, "folder", SHORTCUT_ONLY): {f"{kept}.Pointer", f"{mixed}.Pointer"},
        (PRUNED, "folder", DATA_LOST): {f"{mixed}.Owned"},
        (PRUNED, "folder_schema", WITH_SHORTCUTS): {gone},
        (PRUNED, "folder_schema", AREA_WITH_SOME_SHORTCUTS): {mixed},
        (PRUNED, "table", SHORTCUT_ONLY): {f"{schema}.Customer", f"{dropped}.Customer"},
        (PRUNED, "schema", WITH_SHORTCUTS): {dropped},
    }

    installer = MutationBindings(weaver_session).bind(probe.workspace)
    target = installer.resolve_target(bound)
    context = InstallationContext(
        resolver=installer.resolver,
        store=probe.store,
        target=target,
        targets={bound.id: target},
        spark_sql=installer.spark_sql(),
        spark_sql_batch=installer.spark_sql_batch(),
    )
    results = [
        execute_install_action(
            action,
            None if action.payload is None else payloads[action.payload],
            context=context,
        )
        for action in actions
    ]
    failures = {
        r.action_id: r.error_message for r in results if r.status != "succeeded"
    }
    assert not failures, failures

    # The shortcuts are gone, and with them only what was this Lakehouse's own.
    assert not _await_gone(probe, made)
    for relative in (
        f"Files/{kept}/Pointer",
        f"Files/{gone}",
        f"Files/{mixed}",
        f"Tables/{schema}/Customer",
        f"Tables/{dropped}",
    ):
        assert not probe.store.exists(probe.local(relative)), relative
    assert probe.store.exists(probe.local(f"Files/{kept}"))

    # Read in the external workspace, not through a shortcut.
    assert _source_contents(probe) == before
    assert probe.store.read(probe.source.file()) == before_bytes


# --- what Spark sees through one -----------------------------------------------


def _read(session, workspace, statements: dict[str, str]) -> dict:
    """Ask Spark every question about this moment in one submission.

    Retried as a whole, because Fabric discovers a shortcut asynchronously and
    the first read after creating one can arrive before it does.
    """

    import time

    deadline = time.monotonic() + 180
    while True:
        try:
            return {
                label: session.execute_spark_sql(
                    statement, workspace=workspace, exact_case=True
                )
                for label, statement in statements.items()
            }
        except Exception:
            if time.monotonic() >= deadline:
                raise
            time.sleep(5)


@weaver_test(remote=True, resources={"rest", "livy"})
def test_spark_reads_a_schema_shortcut_as_a_schema(probe, weaver_session):
    """A schema shortcut presents a namespace Spark can name and read.

    The whole namespace, without the item declaring a table in it: four-part
    naming reaches each table the source holds, and ``SHOW TABLES`` lists them.
    That is what a schema shortcut offers over one shortcut per table, and it is
    also why nothing beneath it is Weaver's to manage.
    """

    probe.create(
        path="Tables",
        name=probe.schema,
        source_path=f"Tables/{external_estate.SCHEMA}",
    )
    destination = probe.resolver.spark_destination(probe.target)

    seen = _read(
        weaver_session,
        probe.workspace,
        {
            "tables": f"SHOW TABLES IN {destination.qualified_schema(probe.schema)}",
            "customers": (
                "SELECT CustomerName FROM "
                f"{destination.qualify(probe.schema, 'Customer')} ORDER BY CustomerId"
            ),
            "products": (
                "SELECT ProductName FROM "
                f"{destination.qualify(probe.schema, 'Product')} ORDER BY ProductId"
            ),
        },
    )

    listed = {row["tableName"] for row in seen["tables"]}
    assert set(external_estate.TABLES) <= listed
    assert [row["CustomerName"] for row in seen["customers"]] == [
        name for _id, name in external_estate.TABLES["Customer"][1]
    ]
    assert [row["ProductName"] for row in seen["products"]] == [
        name for _id, name in external_estate.TABLES["Product"][1]
    ]


@weaver_test(remote=True, resources={"rest", "livy"})
def test_a_table_shortcut_carries_its_own_schema(probe, weaver_session):
    """Fabric presents the containing directory as a schema.

    A table shortcut placed under a schema the Lakehouse does not have is
    accepted and is readable by four-part name.
    """

    probe.create(
        path=f"Tables/{probe.schema}",
        name="Customer",
        source_path=external_estate.table_path("Customer"),
    )
    destination = probe.resolver.spark_destination(probe.target)

    seen = _read(
        weaver_session,
        probe.workspace,
        {
            "customers": (
                "SELECT CustomerName FROM "
                f"{destination.qualify(probe.schema, 'Customer')} ORDER BY CustomerId"
            )
        },
    )

    assert [row["CustomerName"] for row in seen["customers"]] == [
        name for _id, name in external_estate.TABLES["Customer"][1]
    ]
