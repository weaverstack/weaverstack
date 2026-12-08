"""``Track changes`` on both engines, switched on in place, from both positions.

One journey (``support.track_changes_journey``) builds tracked Tables on both
engines, each beside an untracked twin, and loads them six times: a first load,
a change with a removal and a new key, the removed key returned beside a key
taking a unique value only an ended row holds, an unchanged load, a load its
stability threshold refuses, and a reload. A full and an incremental load run
on the Lakehouse, and an incremental one on the Warehouse. A Build then
switches every twin on, named in ``no_rebuild`` so that its rows and Bookmark
are kept, and touches no table. One more load clusters each twin, gives the
Warehouse twin its tracked key, and ends and keeps the rows it replaces and
removes in each. The desktop drives it
through its ``ConsoleSession``; Fabric is sent the same source and drives it
through a ``NotebookSession``. Each fixture runs the journey once over the
emptied estate, and its test asserts against what each step left.

The fast tests (``tests/test_track_changes_*``) prove what Weaver renders and
submits; this proves what the statements do in Fabric. That a failed Warehouse
write rolls back is ``test_warehouse_load_primitive.py``'s.

``WEAVER_TRACK_CHANGES_JOURNEY_RESULT`` names a file to write each position's
evidence and times to.
"""

from __future__ import annotations

import inspect
import json
import os
from pathlib import Path

import pytest
from conftest import _empty_warehouse
from support import track_changes_journey as journey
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
        output = os.environ.get("WEAVER_TRACK_CHANGES_JOURNEY_RESULT")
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

    def lake(*, observe, land):
        return weaver_session.execute_python(
            FabricProgram(
                name="track_changes_journey_lakehouse",
                call=_remote_only,
                source=SOURCE
                + "\nemit(_plain(lake_step(spark, "
                + f"{fabric_workspace.workspace!r}, {names['lakehouse']!r}, "
                + f"observe={observe!r}, land={land!r})))\n",
            ),
            workspace=fabric_workspace,
        )

    estate["reset"]()
    return estate["keep"](
        journey.run(
            weaver_session,
            position="remote",
            root=tmp_path_factory.mktemp("track-changes-journey"),
            lake=lake,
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
        + "lake=lambda **step: lake_step("
        + "spark, workspace.workspace, names['lakehouse'], **step), **names)\n"
        + "emit(seen)\n"
    )
    estate["reset"]()
    return estate["keep"](
        weaver_session.execute_python(
            FabricProgram(
                name="track_changes_journey",
                call=_remote_only,
                source=program,
                timeout=HOSTED_TIMEOUT,
                resubmit=False,
            ),
            workspace=fabric_workspace,
        )
    )


@weaver_test(remote=True)
def test_a_tracked_table_keeps_what_its_loads_replace_from_a_desktop(remote_journey):
    journey.assert_journey(remote_journey)


@weaver_test(hosted=True)
def test_a_tracked_table_keeps_what_its_loads_replace_in_fabric(hosted_journey):
    journey.assert_journey(hosted_journey)
