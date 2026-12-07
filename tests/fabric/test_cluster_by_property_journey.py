"""``Cluster by`` added to installed Tables, as whole Builds, from both positions.

One journey (``support.cluster_by_journey``) builds and loads the four Tables
whose clustering path differs, with a View on each engine reading one of them,
adds ``Cluster by`` to all four and builds, and builds once more unchanged.
The desktop drives it through its ``ConsoleSession``; Fabric is sent the same
source and drives it through a ``NotebookSession``. Each fixture runs the
journey once over the emptied estate, and its test asserts against what it saw.

The rule is AGENTS.md's, Build selection. The fast tests
(``tests/test_cluster_by_property_cycle.py``) prove what Weaver plans; this
proves what Fabric does with it, and how long it takes. Changing and removing
clustering are ``test_cluster_by_boundary.py``'s.

``WEAVER_CLUSTER_BY_JOURNEY_RESULT`` names a file to write each position's
evidence and times to.
"""

from __future__ import annotations

import inspect
import json
import os
from pathlib import Path

import pytest
from conftest import _empty_warehouse
from support import cluster_by_journey as journey
from support.weaver_test import register_session, weaver_test

from weaver.sessions.program import FabricProgram
from weaver.sessions.run_in_fabric import _workspace_literal

HOSTED_TIMEOUT = 1800.0

#: The journey's source as a statement body, where a future import cannot lead.
SOURCE = inspect.getsource(journey).replace("from __future__ import annotations\n", "")


def _remote_only():
    raise AssertionError("this program must execute in Fabric")


@pytest.fixture(scope="module")
def estate(
    request,
    fabric_workspace,
    fabric_catalogue,
    fabric_target_lakehouse,
    fabric_empty_lakehouse,
    fabric_lakehouse_cleanup,
    session_disposable_warehouse,
    warehouse_session,
    fabric_initialise_catalogue,
    weaver_session,
):
    """The fixed Lakehouse and Warehouse, emptied before each position's run."""

    register_session(weaver_session)
    lakehouse = fabric_target_lakehouse.name

    def empty_warehouse():
        _empty_warehouse(session_disposable_warehouse, warehouse_session)

    def reset():
        # The Warehouse's claims go while the catalogue that holds them stands.
        empty_warehouse()
        fabric_empty_lakehouse(lakehouse)
        fabric_initialise_catalogue()

    def keep(seen):
        output = os.environ.get("WEAVER_CLUSTER_BY_JOURNEY_RESULT")
        if output:
            path = Path(output)
            held = json.loads(path.read_text()) if path.exists() else {}
            held[seen["position"]] = {"times": journey.times(seen), "seen": seen}
            path.write_text(json.dumps(held, indent=2) + "\n")
        return seen

    fabric_lakehouse_cleanup(lakehouse)
    # Registered last, so it runs first, before the catalogue is cleared.
    request.addfinalizer(empty_warehouse)
    return {
        "reset": reset,
        "keep": keep,
        "names": {
            "lakehouse": lakehouse,
            "warehouse": session_disposable_warehouse.item.name,
            "catalogue": fabric_catalogue.name,
        },
    }


@pytest.fixture(scope="module")
def remote_journey(estate, fabric_workspace, weaver_session, tmp_path_factory):
    names = estate["names"]
    observed = (
        SOURCE
        + "\nemit(_plain(lake_evidence(spark, "
        + f"{fabric_workspace.workspace!r}, {names['lakehouse']!r})))\n"
    )

    def observe_lake():
        return weaver_session.execute_python(
            FabricProgram(
                name="cluster_by_journey_lakehouse",
                call=_remote_only,
                source=observed,
            ),
            workspace=fabric_workspace,
        )

    estate["reset"]()
    return estate["keep"](
        journey.run(
            weaver_session,
            position="remote",
            root=tmp_path_factory.mktemp("cluster-by-journey"),
            observe_lake=observe_lake,
            **names,
        )
    )


@pytest.fixture(scope="module")
def hosted_journey(estate, fabric_workspace, weaver_session):
    names = estate["names"]
    program = (
        SOURCE
        + "\nfrom tempfile import TemporaryDirectory\n"
        + "from weaver.sessions import NotebookSession\n"
        + "from weaver.workspaces import *\n"
        + f"workspace = {_workspace_literal(fabric_workspace)}\n"
        + f"names = {names!r}\n"
        + "with TemporaryDirectory() as root, "
        + "NotebookSession(workspace=workspace, spark=spark) as session:\n"
        + "    seen = run(session, position='hosted', root=root, "
        + "observe_lake=lambda: lake_evidence("
        + "spark, workspace.workspace, names['lakehouse']), **names)\n"
        + "emit(seen)\n"
    )
    estate["reset"]()
    return estate["keep"](
        weaver_session.execute_python(
            FabricProgram(
                name="cluster_by_journey",
                call=_remote_only,
                source=program,
                timeout=HOSTED_TIMEOUT,
                resubmit=False,
            ),
            workspace=fabric_workspace,
        )
    )


@weaver_test(remote=True)
def test_installed_tables_are_clustered_in_place_by_a_build_from_a_desktop(
    remote_journey,
):
    journey.assert_journey(remote_journey)


@weaver_test(hosted=True)
def test_installed_tables_are_clustered_in_place_by_a_build_in_fabric(hosted_journey):
    journey.assert_journey(hosted_journey)
