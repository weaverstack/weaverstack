"""Clustering at creation, and a Lakehouse load's repair, in Fabric.

One scenario (``support.cluster_by_scenario``) executes real Build actions
against the suite's fixed Lakehouse and Warehouse: tables created clustered by
each route. The desktop runs it through its ``ConsoleSession``; Fabric is sent
the same source and runs it through a ``NotebookSession``. Each fixture runs
its engine once, and the tests assert against what it saw.

A load repairs a Lakehouse Table's clustering where Spark is, so only Fabric's
run also has tables that keep their rows gain, change and lose their
clustering. A Warehouse load's repair is
``test_key_reconciliation_primitive.py``'s, and both engines' as whole loads
are ``test_cluster_by_property_journey.py``'s.
"""

from __future__ import annotations

import inspect

import pytest
from support import cluster_by_scenario as scenario
from support.weaver_test import register_session, weaver_test

from weaver.sessions.program import FabricProgram
from weaver.sessions.run_in_fabric import _workspace_literal

HOSTED_TIMEOUT = 1800.0


def _in_fabric(session, workspace, *, engine, item, given=""):
    """Run one engine's scenario inside Fabric and return what it saw."""

    def remote_only():
        raise AssertionError("the hosted scenario must execute in Fabric")

    # The source is sent as a statement body, where a future import cannot lead.
    body = inspect.getsource(scenario).replace(
        "from __future__ import annotations\n", ""
    )
    program = (
        body
        + "\nfrom weaver.sessions import NotebookSession\n"
        + "from weaver.workspaces import *\n"
        + f"workspace = {_workspace_literal(workspace)}\n"
        + "with NotebookSession(workspace=workspace, spark=spark) as session:\n"
        + f"    seen = run_{engine}(session, workspace, position='hosted', "
        + f"{engine}={item!r}{given})\n"
        + "emit(seen)\n"
    )
    return session.execute_python(
        FabricProgram(
            name=f"cluster_by_{engine}",
            call=remote_only,
            source=program,
            timeout=HOSTED_TIMEOUT,
            resubmit=False,
        ),
        workspace=workspace,
    )


@pytest.fixture(scope="module")
def remote_lakehouse(fabric_workspace, fabric_target_lakehouse, weaver_session):
    register_session(weaver_session)
    return scenario.run_lakehouse(
        weaver_session,
        fabric_workspace,
        position="remote",
        lakehouse=fabric_target_lakehouse.name,
    )


@pytest.fixture(scope="module")
def hosted_lakehouse(fabric_workspace, fabric_target_lakehouse, weaver_session):
    register_session(weaver_session)
    return _in_fabric(
        weaver_session,
        fabric_workspace,
        engine="lakehouse",
        item=fabric_target_lakehouse.name,
        given=", native_spark=spark",
    )


@pytest.fixture(scope="module")
def remote_warehouse(fabric_workspace, disposable_warehouse, weaver_session):
    register_session(weaver_session)
    return scenario.run_warehouse(
        weaver_session,
        fabric_workspace,
        position="remote",
        warehouse=disposable_warehouse.item.name,
    )


@pytest.fixture(scope="module")
def hosted_warehouse(fabric_workspace, disposable_warehouse, weaver_session):
    register_session(weaver_session)
    return _in_fabric(
        weaver_session,
        fabric_workspace,
        engine="warehouse",
        item=disposable_warehouse.item.name,
    )


@weaver_test(remote=True)
def test_a_lakehouse_table_is_created_clustered_from_a_desktop(
    remote_lakehouse,
):
    scenario.assert_lakehouse(remote_lakehouse)


@weaver_test(hosted=True)
def test_a_lakehouse_table_is_created_clustered_and_repaired_where_a_load_runs(
    hosted_lakehouse,
):
    scenario.assert_lakehouse(hosted_lakehouse)


@weaver_test(remote=True)
def test_a_warehouse_table_is_created_clustered_from_a_desktop(
    remote_warehouse,
):
    scenario.assert_warehouse(remote_warehouse, position="remote")


@weaver_test(hosted=True)
def test_a_warehouse_table_is_created_clustered_in_fabric(
    hosted_warehouse,
):
    scenario.assert_warehouse(hosted_warehouse, position="hosted")
