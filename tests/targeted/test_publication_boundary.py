"""What the Warehouse to Lakehouse publication boundary proves before it lets go.

A Warehouse settles over TDS and OneLake publishes the table's Delta log after
the fact, so a downstream Lakehouse consumer can read either the previous
snapshot or one whose Parquet files it cannot open yet. These are the decisions
the boundary makes about that interval. What Fabric actually does with the wait
is proven against a real workspace.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from support.weaver_test import weaver_test

from weaver.declaration.metadata import ObjectId
from weaver.declaration.model import WeaverDocumentId, WeaverItemId
from weaver.load_plan import OneLakeReadiness
from weaver.locations import Location
from weaver.run.graph import RunNode
from weaver.run.publication import (
    Replaced,
    await_publication,
    published_commits,
    published_table,
)
from weaver.run.resolution import ONELAKE_PUBLICATION
from weaver.run.result import RunError
from weaver.store import FilesystemStore
from weaver.targets import PhysicalTargetRef


def _commits(node, session):
    """What the producer would have recorded before its load."""

    return published_commits(
        node.physical_target.name, node.publication_of.object_id, session, None
    )


READINESS = (
    OneLakeReadiness(
        target=PhysicalTargetRef("lakehouse", "Published_LH"),
        schema="WH",
        object="Reporting",
    ),
)


def _estate(tmp_path, *, statements=None):
    """A Warehouse table's published log, and a Session that reaches it."""

    root = Location(str(tmp_path / "warehouse"))
    log = root.join("Tables", "Sales", "Customer", "_delta_log")
    store = FilesystemStore()
    store.make_directory(log)

    class Resolver:
        def resolve(self, item, *, item_type):
            return SimpleNamespace(id="warehouse-id", name=item.name)

        def external_root(self, _item):
            return root

        def lakehouse_spark_location(self, item):
            return SimpleNamespace(
                table_path=lambda schema, object: (
                    f"abfss://workspace/{item.name}/Tables/{schema}/{object}"
                )
            )

    class Session:
        def resolver(self, _workspace=None):
            return Resolver()

        def transport_store(self, _workspace=None):
            return store

        def execute_spark_sql_batch(self, batch, *, workspace=None):
            if statements is not None:
                statements.append(tuple(batch))
            return [{"rows": 1}]

    node = RunNode(
        node_id="publish:Warehouse/Reporting_WH/Sales.Customer",
        physical_target=PhysicalTargetRef("warehouse", "Reporting_WH"),
        primitive_kind=ONELAKE_PUBLICATION,
        logical_id=None,
        publication_of=WeaverDocumentId(
            WeaverItemId("Warehouse", "Reporting"), ObjectId("Sales", "Customer")
        ),
        publication_targets=READINESS,
        produced_by="load:Warehouse/Reporting_WH/Sales.Customer",
    )
    return node, log, store, Session()


@weaver_test()
def test_a_table_with_no_published_log_has_no_commits_to_compare(tmp_path):
    """A table published for the first time starts from an empty baseline."""

    node, log, store, session = _estate(tmp_path)
    store.delete(log, recursive=True)

    assert _commits(node, session) == frozenset()


@weaver_test()
def test_the_wait_opens_only_the_files_the_interval_added(tmp_path):
    """A file added and then removed inside the interval is never read."""

    statements: list = []
    node, log, store, session = _estate(tmp_path, statements=statements)
    store.write(
        log / "00000000000000000000.json", b'{"add":{"path":"settled.parquet"}}'
    )
    before = _commits(node, session)
    store.write(
        log / "00000000000000000001.json",
        b'{"add":{"path":"kept.parquet"}}\n{"add":{"path":"gone.parquet"}}',
    )
    store.write(
        log / "00000000000000000002.json",
        b'{"remove":{"path":"gone.parquet"}}\n{"remove":{"path":"settled.parquet"}}',
    )

    await_publication(node, session, None, before=before, readiness=READINESS, poll=0.0)

    root = "abfss://workspace/Published_LH/Tables/WH/Reporting"
    assert statements == [(f"select * from parquet.`{root}/kept.parquet` limit 1",)]


@weaver_test()
def test_a_commit_that_publishes_no_files_needs_no_read(tmp_path):
    """Nothing to open means nothing to wait for."""

    statements: list = []
    node, log, store, session = _estate(tmp_path, statements=statements)
    before = _commits(node, session)
    store.write(log / "00000000000000000000.json", b'{"commitInfo":{"operation":"X"}}')

    await_publication(node, session, None, before=before, readiness=READINESS, poll=0.0)

    assert statements == []


@weaver_test()
def test_a_publication_that_never_arrives_names_the_stale_snapshot(tmp_path):
    """No new commit is a freshness failure, not a readability one."""

    node, log, store, session = _estate(tmp_path)
    store.write(
        log / "00000000000000000000.json", b'{"add":{"path":"settled.parquet"}}'
    )
    before = _commits(node, session)

    with pytest.raises(RunError) as raised:
        await_publication(
            node,
            session,
            None,
            before=before,
            readiness=READINESS,
            timeout=0.0,
            poll=0.0,
        )

    assert "No new OneLake Delta commit appeared" in str(raised.value)
    assert "Retry after publication completes" in str(raised.value)


@weaver_test()
def test_files_that_stay_unreadable_name_the_shortcut_that_cannot_open_them(tmp_path):
    """A commit that arrived and files that will not open is the other failure."""

    node, log, store, session = _estate(tmp_path)
    before = _commits(node, session)
    store.write(log / "00000000000000000000.json", b'{"add":{"path":"kept.parquet"}}')

    class Refusing:
        def __getattr__(self, name):
            return getattr(session, name)

        def execute_spark_sql_batch(self, batch, *, workspace=None):
            raise PermissionError("403")

    with pytest.raises(RunError) as raised:
        await_publication(
            node,
            Refusing(),
            None,
            before=before,
            readiness=READINESS,
            timeout=0.0,
            poll=0.0,
        )

    assert "not readable through its Lakehouse shortcuts" in str(raised.value)
    assert "PermissionError: 403" in str(raised.value)


# --- a load that swapped its table for a copy ---------------------------------
#
# A load that changes a Warehouse table's clustering replaces the table, and
# OneLake publishes the copy as another Delta table whose commits are numbered
# from zero again.


def _commit(table: str, *files: str) -> bytes:
    lines = [f'{{"metaData":{{"id":"{table}"}}}}']
    lines += [f'{{"add":{{"path":"{path}"}}}}' for path in files]
    return "\n".join(lines).encode()


FIRST = "00000000000000000000.json"
SECOND = "00000000000000000001.json"


def _await_copy(node, session, replaced, **options):
    await_publication(
        node,
        session,
        None,
        # The replaced table's commit names say nothing about the copy's.
        before=frozenset({FIRST, SECOND}),
        readiness=READINESS,
        poll=0.0,
        replaced=replaced,
        **options,
    )


@weaver_test()
def test_the_table_a_log_belongs_to_is_read_from_its_first_commit(tmp_path):
    node, log, store, session = _estate(tmp_path)

    assert published_table(store, log) == ""
    store.write(log / FIRST, _commit("table-1", "a.parquet"))
    assert published_table(store, log) == "table-1"
    store.delete(log, recursive=True)
    assert published_table(store, log) is None


@weaver_test()
def test_a_swapped_table_is_waited_for_until_onelake_holds_the_copy(tmp_path):
    """The copy's every file is opened: all of it is new to a reader."""

    statements: list = []
    node, log, store, session = _estate(tmp_path, statements=statements)
    store.write(log / FIRST, _commit("copy", "one.parquet", "two.parquet"))

    _await_copy(node, session, Replaced(table="replaced", wrote=False))

    root = "abfss://workspace/Published_LH/Tables/WH/Reporting"
    assert statements == [
        (
            f"select * from parquet.`{root}/one.parquet` limit 1",
            f"select * from parquet.`{root}/two.parquet` limit 1",
        )
    ]


@weaver_test()
@pytest.mark.parametrize(
    "held",
    ["the replaced table", "no folder", "a first commit not readable yet"],
)
def test_what_onelake_holds_before_the_copy_is_not_taken_for_it(tmp_path, held):
    statements: list = []
    node, log, store, session = _estate(tmp_path, statements=statements)
    if held == "the replaced table":
        store.write(log / FIRST, _commit("replaced", "old.parquet"))
        store.write(log / SECOND, b'{"add":{"path":"older.parquet"}}')
    elif held == "no folder":
        store.delete(log, recursive=True)
    else:
        store.write(log / SECOND, b'{"add":{"path":"late.parquet"}}')

    with pytest.raises(RunError, match="No new OneLake Delta commit appeared"):
        _await_copy(node, session, Replaced(table="replaced", wrote=False), timeout=0.0)

    assert statements == []


@weaver_test()
def test_a_load_that_wrote_after_the_swap_waits_for_a_commit_after_the_copy(tmp_path):
    """OneLake can publish the copy before the load behind it has finished."""

    statements: list = []
    node, log, store, session = _estate(tmp_path, statements=statements)
    store.write(log / FIRST, _commit("copy", "copied.parquet"))
    replaced = Replaced(table="replaced", wrote=True)

    with pytest.raises(RunError, match="No new OneLake Delta commit appeared"):
        _await_copy(node, session, replaced, timeout=0.0)
    assert statements == []

    store.write(log / SECOND, b'{"add":{"path":"loaded.parquet"}}')
    _await_copy(node, session, replaced)

    root = "abfss://workspace/Published_LH/Tables/WH/Reporting"
    assert statements == [
        (
            f"select * from parquet.`{root}/copied.parquet` limit 1",
            f"select * from parquet.`{root}/loaded.parquet` limit 1",
        )
    ]


@weaver_test()
def test_a_table_onelake_did_not_hold_before_the_load_is_waited_for_too(tmp_path):
    """Nothing was held to tell the copy from, so the first table seen is it."""

    statements: list = []
    node, log, store, session = _estate(tmp_path, statements=statements)
    store.write(log / FIRST, _commit("copy", "copied.parquet"))

    _await_copy(node, session, Replaced(table=None, wrote=False))

    assert len(statements) == 1
