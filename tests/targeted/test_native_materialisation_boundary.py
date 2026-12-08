"""Protected materialisation uses native operations on a disposable destination."""

import json
import re
import shutil
from dataclasses import replace
from types import SimpleNamespace

import pytest
from support.weaver_test import weaver_test

from weaver.build_bundle.executors import (
    InstallationContext,
    ResolvedTarget,
    default_executors,
)
from weaver.build_bundle.models import InstallAction
from weaver.build_bundle.targets import BoundTarget
from weaver.fabric.shortcuts import Shortcut
from weaver.locations import Location
from weaver.spark import FabricSparkTarget
from weaver.targets import ItemRef

#: ``SHOW CREATE TABLE`` as Fabric prints a Weaver Delta Table.
CREATED = (
    "CREATE TABLE {name} (\n"
    "  `Id` BIGINT NOT NULL GENERATED ALWAYS AS IDENTITY (START WITH 1 INCREMENT BY 1),\n"
    "  `Customer name` STRING NOT NULL,\n"
    "  `Row insert datetime` TIMESTAMP NOT NULL)\n"
    "USING delta\n"
    "PARTITIONED BY (`Customer name`)\n"
    "TBLPROPERTIES (\n"
    "  'delta.columnMapping.mode' = 'name',\n"
    "  'delta.feature.columnMapping' = 'supported',\n"
    "  'delta.feature.identityColumns' = 'supported')\n"
)

SOURCE_TABLE = "`Demo`.`Source`.`Raw`.`Retained`"
LOCAL_TABLE = "`Demo`.`Destination`.`Raw`.`Retained`"


def spark(calls, statement, created=CREATED.format(name=SOURCE_TABLE)):
    """Record a Spark statement; ``SHOW CREATE TABLE`` answers as Fabric does."""

    calls.append(statement)
    if statement.startswith("SHOW CREATE TABLE"):
        return [{"createtab_stmt": created}]
    return []


def native_case(
    tmp_path, *, kind="folder", name="Retained", warehouse=False, cluster_by=()
):
    calls = []
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    area = "Files" if kind == "folder" else "Tables"
    source_path = source / area / "Raw" / name
    destination_path = destination / area / "Raw" / name
    if kind == "folder":
        (source_path / "nested").mkdir(parents=True)
        (source_path / "nested" / "data.bin").write_bytes(b"\x00\xffretained")
    source_type = "Warehouse" if warehouse else "Lakehouse"
    shortcut = Shortcut(
        f"{area}/Raw", name, "workspace-id", "source-id", f"{area}/Raw/{name}"
    )

    class Resolver:
        workspace = SimpleNamespace(id="workspace-id", name="Demo")

        def external_item(self, target, *, item_type, workspace):
            assert (target, item_type, workspace) == ("Source", source_type, "Demo")
            return SimpleNamespace(
                id="source-id", workspace_id="workspace-id", name="Source"
            )

        def external_root(self, item):
            return Location(str(source))

        def lakehouse(self, item):
            return Location(str(destination))

        def onelake_shortcuts(self, item):
            return (shortcut,)

        def remove_onelake_shortcut(self, item, *, path, name):
            assert item.name == "Destination" and (path, name) == (
                f"{area}/Raw",
                shortcut.name,
            )
            calls.append("remove-shortcut")

    class Store:
        def copy_directory(self, src, dst):
            assert calls == ["remove-shortcut"]
            assert src == Location(str(source_path)) and dst == Location(
                str(destination_path)
            )
            calls.append("copy-directory")
            shutil.copytree(src.path, dst.path)

        def exists(self, location):
            return False

        def read(self, *args):
            pytest.fail("Materialisation read file bytes")

        def list(self, *args, **kwargs):
            pytest.fail("Materialisation enumerated files")

        def delete(self, *args, **kwargs):
            pytest.fail("Materialisation used generic deletion")

    target = BoundTarget(
        "destination",
        "warehouse" if warehouse else "lakehouse",
        "dest-id",
        item_name="Destination",
        workspace_id="workspace-id",
    )
    context = InstallationContext(
        resolver=Resolver(),
        store=Store(),
        target=ResolvedTarget(
            target,
            ItemRef("Destination"),
            destination=None if warehouse else FabricSparkTarget("Demo", "Destination"),
        ),
        spark_sql=lambda statement, **options: spark(calls, statement),
        sql=SimpleNamespace(execute_script=lambda statement: calls.append(statement)),
    )
    instruction = {
        # A Warehouse identity names no area.
        "identity": (
            f"Warehouse/Sales/Raw.{name}"
            if warehouse
            else f"Lakehouse/Sales/{area}/Raw.{name}"
        ),
        "physical_type": kind,
        "area": area,
        "schema": "Raw",
        "name": name,
        "source_workspace": "Demo",
        "source_target": "Source",
        "source_schema": "Raw",
        "source_object": name,
    }
    if cluster_by:
        instruction["cluster_by"] = list(cluster_by)
    action = InstallAction(
        id="materialise",
        kind="materialise_mirror",
        resource_node_id=instruction["identity"],
        executor="materialise_mirror",
        payload="materialise.materialise-mirror.json",
        payload_sha256="recording",
    )
    return (
        context,
        action,
        json.dumps(instruction).encode(),
        calls,
        source_path,
        destination_path,
    )


@weaver_test()
@pytest.mark.parametrize(
    "name", ["Retained", "Monthly files", "文档 é", "literal%20name"]
)
def test_folder_removes_only_shortcut_then_copies_nested_binary_contents(
    tmp_path, name
):
    context, action, payload, calls, source, destination = native_case(
        tmp_path, name=name
    )
    default_executors()["materialise_mirror"].execute(action, payload, context)
    assert calls == ["remove-shortcut", "copy-directory"]
    assert (destination / "nested/data.bin").read_bytes() == (
        source / "nested/data.bin"
    ).read_bytes()
    (destination / "nested/data.bin").write_bytes(b"development")
    assert (source / "nested/data.bin").read_bytes() == b"\x00\xffretained"


@weaver_test()
def test_delta_table_removes_only_shortcut_then_copies_the_source_in_full(tmp_path):
    context, action, payload, calls, *_ = native_case(tmp_path, kind="table")
    result = default_executors()["materialise_mirror"].execute(action, payload, context)
    assert result["mechanism"] == "copy"
    assert calls == [
        "remove-shortcut",
        f"SHOW CREATE TABLE {SOURCE_TABLE}",
        CREATED.format(name=LOCAL_TABLE).replace(
            "GENERATED ALWAYS AS IDENTITY", "GENERATED BY DEFAULT AS IDENTITY"
        ),
        f"INSERT INTO {LOCAL_TABLE} SELECT * FROM {SOURCE_TABLE}",
        f"ALTER TABLE {LOCAL_TABLE} ALTER COLUMN `Id` SYNC IDENTITY",
    ]
    assert not [c for c in calls if "CLONE" in c]


@weaver_test()
@pytest.mark.parametrize(
    "created",
    [
        None,
        "CREATE VIEW `Demo`.`Source`.`Raw`.`Retained` AS SELECT 1",
        CREATED.format(name=SOURCE_TABLE).replace(
            "USING delta\n", "USING delta\nLOCATION 'abfss://elsewhere/Tables/X'\n"
        ),
    ],
    ids=["nothing", "not-a-table", "external-location"],
)
def test_a_source_that_is_not_a_managed_delta_table_is_refused_before_any_write(
    tmp_path, created
):
    from weaver.errors import InstallError

    context, action, payload, calls, *_ = native_case(tmp_path, kind="table")

    def answer(statement, **options):
        calls.append(statement)
        return [{"createtab_stmt": created}] if created is not None else []

    context = replace(context, spark_sql=answer)
    with pytest.raises(InstallError, match="created|managed Delta Table"):
        default_executors()["materialise_mirror"].execute(action, payload, context)
    assert calls == ["remove-shortcut", f"SHOW CREATE TABLE {SOURCE_TABLE}"]


@weaver_test()
@pytest.mark.parametrize("quoted", [False, True])
def test_the_copy_keeps_columns_identity_free_tables_and_backticks(quoted):
    from weaver.build_bundle.executors.materialise_mirror import copy_delta_table

    origin = "`Other workspace`.`T1`.`Raw`.`Odd``name`" if quoted else SOURCE_TABLE
    created = (
        f"CREATE TABLE {origin} (\n"
        "  `Key` INT NOT NULL,\n"
        "  `A ``quoted`` column` STRING COMMENT 'GENERATED later')\n"
        "USING delta\n"
        "TBLPROPERTIES (\n"
        "  'delta.columnMapping.mode' = 'name')\n"
    )
    calls = []
    copy_delta_table(
        lambda statement, **options: spark(calls, statement, created),
        origin,
        LOCAL_TABLE,
    )
    assert calls == [
        f"SHOW CREATE TABLE {origin}",
        created.replace(origin, LOCAL_TABLE, 1),
        f"INSERT INTO {LOCAL_TABLE} SELECT * FROM {origin}",
    ]


@weaver_test()
@pytest.mark.parametrize("kind", ["folder", "table"])
def test_materialisation_waits_for_removed_shortcut_namespace_before_native_write(
    tmp_path, kind
):
    from weaver.build_bundle.executors.base import Waiting

    context, action, payload, calls, *_ = native_case(tmp_path, kind=kind)
    occupied = iter((True, False))
    context.store.exists = lambda location: next(occupied)
    executor = default_executors()["materialise_mirror"]
    waiting = executor.execute(action, payload, context)
    assert isinstance(waiting, Waiting)
    assert calls == ["remove-shortcut"]
    context.resolver.onelake_shortcuts = lambda item: ()
    result = executor.execute(action, payload, context, state=waiting.state)
    assert result["mechanism"] == ("recursive_copy" if kind == "folder" else "copy")
    assert calls[0] == "remove-shortcut"
    assert len(calls) == (2 if kind == "folder" else 5)


@weaver_test()
def test_a_refused_destination_probe_is_waited_on(tmp_path):
    from weaver.build_bundle.executors.base import Waiting

    context, action, payload, calls, *_ = native_case(tmp_path)
    probes = []

    def refuses_once(location):
        probes.append(location)
        if len(probes) == 1:
            raise RuntimeError('Operation failed: "Forbidden", 403, HEAD')
        return False

    context.store.exists = refuses_once
    executor = default_executors()["materialise_mirror"]
    waiting = executor.execute(action, payload, context)
    assert isinstance(waiting, Waiting) and calls == ["remove-shortcut"]
    context.resolver.onelake_shortcuts = lambda item: ()
    result = executor.execute(action, payload, context, state=waiting.state)
    assert result["mechanism"] == "recursive_copy" and len(probes) == 2


#: Spark's errors as the Agent C Build reported them (abridged).
PATH_RELEASED = (
    "An error occurred while calling o417.sql.\n: java.io.FileNotFoundException: "
    'Operation failed: "Not Found", 404, GET, http://onelake.dfs.fabric.microsoft.com/'
    "ws?upn=false&resource=filesystem&directory=item/Tables/Raw/Retained, "
    'PathNotFound, "The specified path does not exist."\n\tat org.apache.spark.sql.'
    "delta.commands.CreateDeltaTableCommand.assertPathEmpty"
)
TABLE_GONE = (
    "[TABLE_OR_VIEW_NOT_FOUND] The table or view `spark_catalog`.`encoded`.`Retained` "
    "cannot be found. Verify the spelling and correctness of the schema and catalog."
    "\nSQLSTATE: 42P01"
)
COPY_STATEMENTS = [
    f"SHOW CREATE TABLE {SOURCE_TABLE}",
    f"DROP TABLE IF EXISTS {LOCAL_TABLE}",
    CREATED.format(name=LOCAL_TABLE).replace(
        "GENERATED ALWAYS AS IDENTITY", "GENERATED BY DEFAULT AS IDENTITY"
    ),
    f"INSERT INTO {LOCAL_TABLE} SELECT * FROM {SOURCE_TABLE}",
    f"ALTER TABLE {LOCAL_TABLE} ALTER COLUMN `Id` SYNC IDENTITY",
]


class Lakehouse:
    """Spark over a destination that holds at most the local Table.

    ``CREATE TABLE`` over an existing Table is refused, as Delta refuses it, so
    a copy that does not start clean fails. ``failures`` raise once each, in
    order, from the first statement starting with their prefix.
    """

    def __init__(self, calls, *, local=False, failures=()):
        self.calls = calls
        self.local = local
        self.failures = list(failures)

    def __call__(self, statement, **options):
        self.calls.append(statement)
        if self.failures and statement.startswith(self.failures[0][0]):
            prefix, error = self.failures.pop(0)
            if prefix == "CREATE" and error is TABLE_GONE:
                self.local = True  # made, then not found (see the result)
            raise RuntimeError(error)
        if statement.startswith("SHOW CREATE TABLE"):
            return [{"createtab_stmt": CREATED.format(name=SOURCE_TABLE)}]
        if statement.startswith("DROP TABLE IF EXISTS"):
            self.local = False
        elif statement.startswith("CREATE TABLE"):
            if self.local:
                raise RuntimeError(
                    "[DELTA_TABLE_ALREADY_EXISTS] Table already exists: Retained"
                )
            self.local = True
        return []


def retried_case(tmp_path, **lakehouse):
    context, action, payload, calls, *_ = native_case(tmp_path, kind="table")
    spark_sql = Lakehouse(calls, **lakehouse)
    return replace(context, spark_sql=spark_sql), action, payload, calls, spark_sql


def shortcut_released(context):
    """After its removal the shortcut is no longer listed, and an earlier
    attempt's Table would answer for the path: a retry must not wait on it."""

    context.resolver.onelake_shortcuts = lambda item: ()
    context.store.exists = lambda location: pytest.fail("a retry probed the path")


@weaver_test()
@pytest.mark.parametrize(
    "failure",
    [("CREATE", PATH_RELEASED), ("CREATE", TABLE_GONE), ("INSERT", TABLE_GONE)],
    ids=["create-path-released", "create-table-gone", "insert-table-gone"],
)
def test_an_interrupted_copy_is_retried_from_the_start_and_then_succeeds(
    tmp_path, failure
):
    from weaver.build_bundle.executors.base import Waiting
    from weaver.build_bundle.executors.materialise_mirror import COPY_RETRY_INTERVAL

    context, action, payload, calls, lakehouse = retried_case(
        tmp_path, failures=[failure]
    )
    executor = default_executors()["materialise_mirror"]
    waiting = executor.execute(action, payload, context)
    assert isinstance(waiting, Waiting) and waiting.delay == COPY_RETRY_INTERVAL
    assert waiting.state["attempt"] == 2
    assert waiting.state["interrupted"][0].startswith(failure[0])
    first = calls.index(f"SHOW CREATE TABLE {SOURCE_TABLE}")
    assert calls[0] == "remove-shortcut" and calls[first:][-1].startswith(failure[0])
    del calls[:]
    shortcut_released(context)
    result = executor.execute(action, payload, context, state=waiting.state)
    assert calls == COPY_STATEMENTS
    assert result["mechanism"] == "copy" and result["attempts"] == 2
    assert result["interrupted"] == waiting.state["interrupted"]
    assert lakehouse.local


@weaver_test()
@pytest.mark.parametrize(
    "failure",
    [
        ("SHOW CREATE", TABLE_GONE),
        ("SHOW CREATE", PATH_RELEASED),
        ("CREATE", "[DELTA_CREATE_TABLE_WITH_NON_EMPTY_LOCATION] not empty"),
        ("INSERT", PATH_RELEASED),
        ("INSERT", "[DELTA_FAILED_TO_MERGE_FIELDS] Failed to merge fields"),
        ("ALTER", "Py4JJavaError: java.lang.OutOfMemoryError"),
    ],
    ids=[
        "source-not-found",
        "source-path-not-found",
        "create-location-not-empty",
        "insert-path-not-found",
        "insert-schema",
        "sync-identity",
    ],
)
def test_any_other_error_fails_at_once(tmp_path, failure):
    context, action, payload, calls, _ = retried_case(tmp_path, failures=[failure])
    with pytest.raises(RuntimeError, match=re.escape(failure[1][:20])):
        default_executors()["materialise_mirror"].execute(action, payload, context)
    assert calls[-1].startswith(failure[0])
    assert not [c for c in calls if c.startswith("DROP")]


@weaver_test()
def test_an_attempt_finding_an_earlier_attempts_table_drops_it_then_copies(tmp_path):
    from weaver.build_bundle.executors.base import Waiting

    # The first attempt makes the Table, then its INSERT is interrupted.
    context, action, payload, calls, lakehouse = retried_case(
        tmp_path, failures=[("INSERT", TABLE_GONE)]
    )
    executor = default_executors()["materialise_mirror"]
    waiting = executor.execute(action, payload, context)
    assert isinstance(waiting, Waiting) and lakehouse.local
    del calls[:]
    shortcut_released(context)
    executor.execute(action, payload, context, state=waiting.state)
    assert calls == COPY_STATEMENTS
    assert calls.index(f"DROP TABLE IF EXISTS {LOCAL_TABLE}") > calls.index(
        f"SHOW CREATE TABLE {SOURCE_TABLE}"
    )


@weaver_test()
def test_a_retry_whose_source_cannot_be_read_drops_nothing(tmp_path):
    context, action, payload, calls, lakehouse = retried_case(
        tmp_path,
        failures=[("INSERT", TABLE_GONE), ("SHOW CREATE", "[PERMISSION_DENIED]")],
    )
    executor = default_executors()["materialise_mirror"]
    waiting = executor.execute(action, payload, context)
    del calls[:]
    shortcut_released(context)
    with pytest.raises(RuntimeError, match="PERMISSION_DENIED"):
        executor.execute(action, payload, context, state=waiting.state)
    assert calls == [f"SHOW CREATE TABLE {SOURCE_TABLE}"] and lakehouse.local


@weaver_test()
def test_a_retry_never_drops_through_a_shortcut_still_listed(tmp_path):
    from weaver.errors import InstallError

    context, action, payload, calls, _ = retried_case(
        tmp_path, failures=[("CREATE", PATH_RELEASED)]
    )
    executor = default_executors()["materialise_mirror"]
    waiting = executor.execute(action, payload, context)
    del calls[:]
    with pytest.raises(InstallError, match="shortcut is still listed"):
        executor.execute(action, payload, context, state=waiting.state)
    assert calls == []


@weaver_test()
def test_the_attempts_are_bounded(tmp_path):
    from weaver.build_bundle.executors.base import Waiting
    from weaver.build_bundle.executors.materialise_mirror import COPY_ATTEMPTS
    from weaver.errors import InstallError

    context, action, payload, calls, _ = retried_case(
        tmp_path, failures=[("CREATE", PATH_RELEASED)] * (COPY_ATTEMPTS + 1)
    )
    executor = default_executors()["materialise_mirror"]
    outcome = executor.execute(action, payload, context)
    shortcut_released(context)
    with pytest.raises(InstallError, match=f"each of {COPY_ATTEMPTS} attempts"):
        while isinstance(outcome, Waiting):
            outcome = executor.execute(action, payload, context, state=outcome.state)
    assert len([c for c in calls if c.startswith("CREATE")]) == COPY_ATTEMPTS


@weaver_test()
@pytest.mark.parametrize("left", [True, False], ids=["half-made-copy", "nothing"])
def test_a_retried_build_after_a_failed_copy_completes_it(tmp_path, left):
    """The failed Build removed the shortcut; its copy may have made the Table."""

    context, action, payload, calls, lakehouse = retried_case(tmp_path, local=left)
    context.resolver.onelake_shortcuts = lambda item: ()
    result = default_executors()["materialise_mirror"].execute(action, payload, context)
    assert calls == COPY_STATEMENTS
    assert result["mechanism"] == "copy" and "attempts" not in result
    assert lakehouse.local


#: The copy has its source's rows and no key constraint, so the item's own
#: ``_.[Reconcile keys]`` gives it the key its dictionary row records.
WAREHOUSE_COPY = [
    "DROP VIEW [Raw].[Retained];",
    "CREATE TABLE [Raw].[Retained] AS SELECT * FROM [Source].[Raw].[Retained];",
    "EXEC [_].[Reconcile keys] @object_name = N'Raw.Retained', @item_name = N'Sales';",
]


@weaver_test()
def test_warehouse_table_replaces_local_wrapper_view_with_source_rows_via_ctas(
    tmp_path,
):
    context, action, payload, calls, *_ = native_case(
        tmp_path, kind="table", warehouse=True
    )
    default_executors()["materialise_mirror"].execute(action, payload, context)
    assert calls == WAREHOUSE_COPY


@weaver_test()
def test_warehouse_copy_is_created_clustered_as_its_document_declares(tmp_path):
    context, action, payload, calls, *_ = native_case(
        tmp_path, kind="table", warehouse=True, cluster_by=["Customer name", "Id"]
    )
    default_executors()["materialise_mirror"].execute(action, payload, context)
    assert calls == [
        "DROP VIEW [Raw].[Retained];",
        "CREATE TABLE [Raw].[Retained] with (cluster by ([Customer name], [Id])) "
        "AS SELECT * FROM [Source].[Raw].[Retained];",
        WAREHOUSE_COPY[-1],
    ]


def clustering_spark(calls, statement, *, source_clustered):
    """Spark over a source Table that is, or is not, clustered by ``Id``.

    The local Table is created from the source's statement, so it starts
    clustered as the source is.
    """

    created = CREATED.format(name=SOURCE_TABLE).replace(
        "PARTITIONED BY (`Customer name`)",
        "CLUSTER BY (`Id`)" if source_clustered else "",
    )
    if statement.startswith("DESCRIBE DETAIL"):
        calls.append(statement)
        return [{"clusteringColumns": ["Id"] if source_clustered else []}]
    if statement.startswith("DESCRIBE TABLE"):
        calls.append(statement)
        return [
            {"col_name": "Id", "data_type": "bigint"},
            {"col_name": "Customer name", "data_type": "string"},
            {"col_name": "Row insert datetime", "data_type": "timestamp"},
        ]
    return spark(calls, statement, created)


@weaver_test()
@pytest.mark.parametrize(
    "source_clustered, declared, aligned",
    [
        pytest.param(
            False,
            ["Customer name"],
            [
                f"DESCRIBE DETAIL {LOCAL_TABLE}",
                f"DESCRIBE TABLE {LOCAL_TABLE}",
                f"ALTER TABLE {LOCAL_TABLE} CLUSTER BY (`Customer name`)",
            ],
            id="declared-over-an-unclustered-source",
        ),
        pytest.param(
            True,
            [],
            [
                f"DESCRIBE DETAIL {LOCAL_TABLE}",
                f"ALTER TABLE {LOCAL_TABLE} CLUSTER BY NONE",
            ],
            id="none-declared-over-a-clustered-source",
        ),
        pytest.param(
            True,
            ["Id"],
            [f"DESCRIBE DETAIL {LOCAL_TABLE}"],
            id="declared-as-the-source",
        ),
    ],
)
def test_lakehouse_copy_is_clustered_as_its_document_declares_before_rows_arrive(
    source_clustered, declared, aligned
):
    from weaver.build_bundle.executors.materialise_mirror import copy_delta_table

    calls = []
    copy_delta_table(
        lambda statement, **options: clustering_spark(
            calls, statement, source_clustered=source_clustered
        ),
        SOURCE_TABLE,
        LOCAL_TABLE,
        cluster_by=declared,
    )
    created, *between, inserted, synced = calls[1:]
    assert created.startswith(f"CREATE TABLE {LOCAL_TABLE} (")
    assert between == aligned
    assert inserted == f"INSERT INTO {LOCAL_TABLE} SELECT * FROM {SOURCE_TABLE}"
    assert synced == f"ALTER TABLE {LOCAL_TABLE} ALTER COLUMN `Id` SYNC IDENTITY"


@weaver_test()
def test_lakehouse_copy_executor_passes_its_documents_clustering(tmp_path):
    context, action, payload, calls, *_ = native_case(
        tmp_path, kind="table", cluster_by=["Customer name"]
    )
    context = replace(
        context,
        spark_sql=lambda statement, **options: clustering_spark(
            calls, statement, source_clustered=False
        ),
    )
    default_executors()["materialise_mirror"].execute(action, payload, context)
    assert f"ALTER TABLE {LOCAL_TABLE} CLUSTER BY (`Customer name`)" in calls
    assert calls.index(
        f"ALTER TABLE {LOCAL_TABLE} CLUSTER BY (`Customer name`)"
    ) < calls.index(f"INSERT INTO {LOCAL_TABLE} SELECT * FROM {SOURCE_TABLE}")


@weaver_test()
def test_warehouse_own_source_with_implicit_workspace_is_refused_before_drop(tmp_path):
    from dataclasses import replace

    from weaver.errors import InstallError

    context, action, payload, calls, *_ = native_case(
        tmp_path, kind="table", warehouse=True
    )
    context = replace(
        context,
        target=replace(
            context.target,
            bound=replace(context.target.bound, item_id="source-id", workspace_id=None),
        ),
    )
    with pytest.raises(InstallError, match="overlaps"):
        default_executors()["materialise_mirror"].execute(action, payload, context)
    assert calls == []


@weaver_test()
def test_warehouse_ctas_uses_resolved_workspace_when_bound_target_omits_id(tmp_path):
    from dataclasses import replace

    context, action, payload, calls, *_ = native_case(
        tmp_path, kind="table", warehouse=True
    )
    context = replace(
        context,
        target=replace(
            context.target, bound=replace(context.target.bound, workspace_id=None)
        ),
    )
    default_executors()["materialise_mirror"].execute(action, payload, context)
    assert calls == WAREHOUSE_COPY


class NotebookFs:
    """``notebookutils.fs`` as Fabric copies directories.

    ``fastcp`` copies a named directory as a child of its destination, copies
    the contents of ``directory/*``, and skips empty directories. ``cp`` copies
    a directory to an absent destination exactly.
    """

    def __init__(self, tree, *, fast=True):
        self.tree = dict(tree)
        if fast:
            self.fastcp = self._fastcp

    def exists(self, path):
        return path in self.tree

    def ls(self, path):
        prefix = path + "/"
        return [
            SimpleNamespace(name=key[len(prefix) :], path=key, isDir=value is None)
            for key, value in sorted(self.tree.items())
            if key.startswith(prefix) and "/" not in key[len(prefix) :]
        ]

    def mkdirs(self, path):
        while path not in self.tree and "/" in path:
            self.tree[path] = None
            path = path.rsplit("/", 1)[0]
        return True

    def _below(self, root):
        return {
            key[len(root) :]: value
            for key, value in self.tree.items()
            if key.startswith(root + "/")
        }

    def _fastcp(self, source, destination, recurse):
        if source.endswith("/*"):
            source = source[:-2]
        else:
            destination += "/" + source.rsplit("/", 1)[1]
        for relative, value in self._below(source).items():
            if value is not None:
                self.mkdirs((destination + relative).rsplit("/", 1)[0])
                self.tree[destination + relative] = value
        return True

    def cp(self, source, destination, recurse):
        assert destination not in self.tree
        self.mkdirs(destination)
        for relative, value in self._below(source).items():
            self.tree[destination + relative] = value
        return True


SOURCE = (
    "abfss://workspace@onelake.dfs.fabric.microsoft.com/source/Files/Raw/Monthly 文档"
)
DESTINATION = (
    "abfss://workspace@onelake.dfs.fabric.microsoft.com/dev/Files/Raw/Monthly 文档"
)


@weaver_test()
@pytest.mark.parametrize("fast", [False, True])
@pytest.mark.parametrize(
    "contents",
    [
        {"/a.csv": b"a", "/_changes": None, "/_changes/1.json": b"{}", "/empty": None},
        {"/empty": None, "/empty/deeper": None},
        {},
    ],
    ids=["files-and-empty-directories", "only-empty-directories", "empty"],
)
def test_fabric_store_copies_directory_contents_exactly(fast, contents):
    from weaver.fabric.store import FabricStore

    fs = NotebookFs(
        {SOURCE: None, **{SOURCE + key: value for key, value in contents.items()}},
        fast=fast,
    )
    FabricStore(fs).copy_directory(Location(SOURCE), Location(DESTINATION))
    assert DESTINATION in fs.tree and fs.tree[DESTINATION] is None
    assert fs._below(DESTINATION) == fs._below(SOURCE) == contents


@weaver_test()
def test_native_directory_copy_false_result_is_a_failure():
    from weaver.fabric.store import FabricStore
    from weaver.store import StoreError

    fs = NotebookFs({SOURCE: None, SOURCE + "/a.csv": b"a"})
    fs.fastcp = lambda *args: False
    with pytest.raises(StoreError, match="copy"):
        FabricStore(fs).copy_directory(Location(SOURCE), Location(DESTINATION))


@weaver_test()
def test_archive_store_routes_directory_copy_to_native_transport():
    from weaver.sessions.archive_runtime import ArchiveStore

    calls = []
    native = SimpleNamespace(copy_directory=lambda *args: calls.append(args))
    source, destination = (
        Location("abfss://workspace@host/source/Files/A"),
        Location("abfss://workspace@host/dev/Files/A"),
    )
    ArchiveStore(native=native, dfs=SimpleNamespace()).copy_directory(
        source, destination
    )
    assert calls == [(source, destination)]


@weaver_test()
def test_failed_native_copy_leaves_source_unchanged_and_propagates_failure(tmp_path):
    from weaver.errors import InstallError

    context, action, payload, calls, source, destination = native_case(tmp_path)

    def fail(*args):
        raise InstallError("native copy failed")

    context.store.copy_directory = fail
    with pytest.raises(InstallError, match="native copy failed"):
        default_executors()["materialise_mirror"].execute(action, payload, context)
    assert calls == ["remove-shortcut"]
    assert not destination.exists()
    assert (source / "nested/data.bin").read_bytes() == b"\x00\xffretained"


@weaver_test()
def test_changed_destination_pointer_is_refused_without_source_or_destination_mutation(
    tmp_path,
):
    from weaver.errors import InstallError

    context, action, payload, calls, *_ = native_case(tmp_path)
    context.resolver.onelake_shortcuts = lambda item: (
        Shortcut(
            "Files/Raw",
            "Retained",
            "workspace-id",
            "different-source",
            "Files/Raw/Retained",
        ),
    )
    with pytest.raises(InstallError, match="recorded source"):
        default_executors()["materialise_mirror"].execute(action, payload, context)
    assert calls == []
