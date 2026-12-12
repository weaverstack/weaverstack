"""A Warehouse waits until a Lakehouse's SQL endpoint lists what it will read.

A completed metadata refresh does not mean the endpoint already lists a new
shortcut table, so the reader asks through its own connection.
"""

from __future__ import annotations

import json

import pytest
from support.weaver_test import weaver_test

from weaver.build_bundle.executors import endpoint_objects
from weaver.build_bundle.executors.base import InstallationContext, Waiting
from weaver.build_bundle.executors.endpoint_objects import EndpointObjectsExecutor
from weaver.errors import InstallError

PAYLOAD = json.dumps(
    {"objects": [["Input_Dev", "Sales", "Customer"], ["Input_Dev", "Sales", "Order"]]}
).encode()


class _Endpoint:
    """Lists what it has been told it lists, case as Fabric happens to say it."""

    def __init__(self, *listed):
        self.listed = list(listed)
        self.asked = []

    def query(self, statement):
        self.asked.append(statement)
        return [{"table_schema": s, "table_name": n} for s, n in self.listed]


class _Resolver:
    """Fabric's refresh, answering with the tables each sync could not reach."""

    def __init__(self, *failures):
        self.refreshed = []
        self.failures = list(failures)

    def start_sql_endpoint_refresh(self, item, *, tables=None):
        self.refreshed.append((item.name, tables))
        failed = self.failures.pop(0) if self.failures else {}
        return {"done": True, "failed_tables": failed}


def _context(sql, resolver=None):
    return InstallationContext(
        resolver=resolver or _Resolver(), store=None, target=None, sql=sql
    )


@weaver_test()
def test_the_wait_ends_once_every_object_is_listed():
    endpoint = _Endpoint(("sales", "customer"))
    context = _context(endpoint)
    executor = EndpointObjectsExecutor()

    waiting = executor.execute(None, PAYLOAD, context)
    assert isinstance(waiting, Waiting)
    assert waiting.state["objects"] == [["Input_Dev", "Sales", "Order"]]

    endpoint.listed.append(("Sales", "Order"))
    done = executor.execute(None, None, context, state=waiting.state)

    assert "visible_after_seconds" in done
    assert all("[Input_Dev].INFORMATION_SCHEMA.TABLES" in s for s in endpoint.asked)


@weaver_test()
def test_a_missing_object_asks_fabric_to_sync_it_again(monkeypatch):
    resolver = _Resolver()
    context = _context(_Endpoint(), resolver)
    executor = EndpointObjectsExecutor()
    monkeypatch.setattr(endpoint_objects, "REFRESH_INTERVAL", 0.0)

    executor.execute(None, PAYLOAD, context)

    assert resolver.refreshed == [
        ("Input_Dev", [("Sales", "Customer"), ("Sales", "Order")])
    ]


@weaver_test()
def test_an_object_never_listed_fails_by_name(monkeypatch):
    context = _context(_Endpoint(("Sales", "Customer")))
    executor = EndpointObjectsExecutor()
    monkeypatch.setattr(endpoint_objects, "TIMEOUT", 0.0)

    with pytest.raises(InstallError, match=r"Input_Dev\.Sales\.Order"):
        executor.execute(None, PAYLOAD, context)


@weaver_test()
def test_only_what_an_endpoint_lists_is_waited_for():
    """An endpoint lists Lakehouse tables and table shortcuts, never Spark views."""

    from types import SimpleNamespace

    from weaver.build_bundle.shortcuts import _endpoint_lists
    from weaver.declaration.metadata import TABLE, VIEW

    table, view, pointer, folder = (
        f"Lakehouse/Sales/Tables/Sales.{name}"
        for name in ("Customer", "Recent", "Order", "Drop")
    )

    def shortcut(destination, **form):
        flags = {"is_files": False, "is_view": False, "is_schema": False, **form}
        return SimpleNamespace(destination=destination, **flags)

    repository = SimpleNamespace(
        source_documents={
            table: SimpleNamespace(kind=TABLE),
            view: SimpleNamespace(kind=VIEW),
        },
        shortcuts=(shortcut(pointer), shortcut(folder, is_files=True)),
    )

    assert _endpoint_lists(repository, table)
    assert not _endpoint_lists(repository, view)
    assert _endpoint_lists(repository, pointer)
    assert not _endpoint_lists(repository, folder)


NOT_FOUND = (
    "DeltaTableNotFound: Delta table 'Tables\\Sales\\Order\\_delta_log' not found."
)


def _waits(executor, context, state):
    result = executor.execute(None, None, context, state=state)
    assert isinstance(result, Waiting)
    return result.state


@weaver_test()
def test_a_reported_sync_failure_keeps_the_wait(monkeypatch):
    """Fabric reports a new shortcut as not found for minutes before it syncs."""

    resolver = _Resolver({"Sales.Order": NOT_FOUND}, {"Sales.Order": NOT_FOUND})
    endpoint = _Endpoint(("Sales", "Customer"))
    context = _context(endpoint, resolver)
    executor = EndpointObjectsExecutor()
    monkeypatch.setattr(endpoint_objects, "REFRESH_INTERVAL", 0.0)

    state = executor.execute(None, PAYLOAD, context).state
    state = _waits(executor, context, state)
    endpoint.listed.append(("Sales", "Order"))

    assert "visible_after_seconds" in executor.execute(None, None, context, state=state)
    assert len(resolver.refreshed) == 2


@weaver_test()
def test_a_timeout_names_each_table_with_the_reason_fabric_last_gave(monkeypatch):
    resolver = _Resolver({"sales.order": NOT_FOUND})
    context = _context(_Endpoint(), resolver)
    executor = EndpointObjectsExecutor()
    monkeypatch.setattr(endpoint_objects, "REFRESH_INTERVAL", 0.0)
    state = executor.execute(None, PAYLOAD, context).state
    monkeypatch.setattr(endpoint_objects, "TIMEOUT", 0.0)

    with pytest.raises(InstallError) as raised:
        executor.execute(None, None, context, state=state)

    message = str(raised.value)
    assert "  Input_Dev.Sales.Customer\n" in message
    assert "Input_Dev.Sales.Order: Fabric reported DeltaTableNotFound" in message
    assert message.endswith("Retry once Fabric has synced them.")


@weaver_test()
def test_the_wait_outlasts_its_own_limit_so_its_failure_names_the_tables():
    from weaver.mutation.executor import physical_driver

    driver = physical_driver(EndpointObjectsExecutor(), {}, required_capabilities=())

    assert driver.timeout > endpoint_objects.TIMEOUT


class _Lakehouse:
    """A resolver whose Lakehouse tables root is a local directory."""

    def __init__(self, root, *failures):
        self.root = root
        self.inner = _Resolver(*failures)
        self.refreshed = self.inner.refreshed

    def start_sql_endpoint_refresh(self, item, *, tables=None):
        return self.inner.start_sql_endpoint_refresh(item, tables=tables)

    def tables_root(self, item):
        from weaver.locations import Location

        return Location(str(self.root / item.name / "Tables"))


def _built(root, *tables):
    for schema, name in tables:
        (root / "Input_Dev" / "Tables" / schema / name / "_delta_log").mkdir(
            parents=True
        )


@weaver_test()
def test_a_reported_table_with_no_delta_log_fails_at_once(tmp_path, monkeypatch):
    """A table its Lakehouse never built will never be listed."""

    from weaver.store import FilesystemStore

    _built(tmp_path, ("Sales", "Customer"))
    resolver = _Lakehouse(tmp_path, {"Sales.Order": NOT_FOUND})
    context = InstallationContext(
        resolver=resolver, store=FilesystemStore(), target=None, sql=_Endpoint()
    )
    monkeypatch.setattr(endpoint_objects, "REFRESH_INTERVAL", 0.0)

    with pytest.raises(InstallError) as raised:
        EndpointObjectsExecutor().execute(None, PAYLOAD, context)

    message = str(raised.value)
    assert "  Input_Dev.Sales.Order\n" in message
    assert "Customer" not in message
    assert message.endswith("Build the Lakehouse item that declares them, then retry.")


@weaver_test()
def test_a_reported_table_that_exists_keeps_the_wait(tmp_path, monkeypatch):
    """A built table Fabric has not synced yet, such as a new shortcut, waits."""

    from weaver.store import FilesystemStore

    _built(tmp_path, ("Sales", "Customer"), ("Sales", "Order"))
    resolver = _Lakehouse(tmp_path, {"Sales.Order": NOT_FOUND})
    context = InstallationContext(
        resolver=resolver, store=FilesystemStore(), target=None, sql=_Endpoint()
    )
    monkeypatch.setattr(endpoint_objects, "REFRESH_INTERVAL", 0.0)

    waiting = EndpointObjectsExecutor().execute(None, PAYLOAD, context)

    assert isinstance(waiting, Waiting)


@weaver_test()
def test_a_table_built_in_another_case_keeps_the_wait(tmp_path, monkeypatch):
    """OneLake keeps the case a table was created with; the endpoint ignores it."""

    from weaver.store import FilesystemStore

    _built(tmp_path, ("Sales", "Customer"), ("Sales", "order"))
    resolver = _Lakehouse(tmp_path, {"Sales.Order": NOT_FOUND})
    context = InstallationContext(
        resolver=resolver, store=FilesystemStore(), target=None, sql=_Endpoint()
    )
    monkeypatch.setattr(endpoint_objects, "REFRESH_INTERVAL", 0.0)

    waiting = EndpointObjectsExecutor().execute(None, PAYLOAD, context)

    assert isinstance(waiting, Waiting)


class _ListedStore:
    """A store that lists exactly the paths it holds, case as written."""

    def __init__(self, *paths):
        self.paths = set(paths)

    def list(self, location):
        from types import SimpleNamespace

        from weaver.locations import Location

        prefix = location.value.rstrip("/") + "/"
        names = {
            path[len(prefix) :].split("/")[0]
            for path in self.paths
            if path.startswith(prefix)
        }
        return [
            SimpleNamespace(name=name, location=Location(prefix + name))
            for name in sorted(names)
        ]

    def exists(self, location):
        prefix = location.value.rstrip("/")
        return any(
            path == prefix or path.startswith(prefix + "/") for path in self.paths
        )


@weaver_test()
def test_every_schema_folder_matching_in_another_case_is_searched():
    """Two folders whose names differ only in case are both searched.

    Whether OneLake holds such a pair is a Fabric question, answered in
    `tests/fabric/test_onelake_store_primitive.py`.
    """

    from weaver.locations import Location

    store = _ListedStore(
        "root/Tables/Sales/Customer/_delta_log/0.json",
        "root/Tables/sales/order/_delta_log/0.json",
    )
    tables = Location("root/Tables")

    assert endpoint_objects._has_delta_log(store, tables, "Sales", "Order")
    assert endpoint_objects._has_delta_log(store, tables, "SALES", "customer")
    assert not endpoint_objects._has_delta_log(store, tables, "Sales", "Invoice")
