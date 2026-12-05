"""A touched mirror is materialised in Fabric, by each Lakehouse copy path.

Rule 1 of Build selection (AGENTS.md): a borrowed Table or Folder a Build
touches is materialised, a copy and not a load, unless ``rebuild`` names it.
Its build date moves when it is impacted, and is kept when only ``no_impact``
touched it.

A source Lakehouse is built and loaded, then mirrored into a second
Lakehouse. Then, in sequence:

.. code-block:: text

    no_impact   DWG.Customer changes only how it compares, under no_impact: it
                is SHALLOW CLONEd in holding the source's rows, keeps its
                build date, and its readers stay borrowed
    impacted    Raw.CustomerCsv's description changes: the Folder is copied
                in, and its date moves; impact reaches DWG.Order, which is
                cloned in with its date moved

The source is never written, and the next Build does nothing. The Warehouse
path, CTAS, is ``test_warehouse_mirror_journey``.
"""

from __future__ import annotations

from support.build_envs import LAKEHOUSE_JOURNEY_FIXTURE
from support.weaver_test import weaver_test

import weaver
from weaver.spark import FabricSparkTarget
from weaver.targets import ItemRef, WarehouseTarget

ITEM = "Lakehouse/Sales"
CUSTOMER = "Tables/DWG/Customer"
ORDER = "Tables/DWG/Order"
READER = "Tables/DWG/NamedCustomer"
FOLDER = "Files/Raw/CustomerCsv"


@weaver_test(remote=True, resources={"rest", "tds", "livy", "onelake"})
def test_a_touched_mirror_is_materialised_by_clone_and_by_folder_copy(
    fabric_workspace,
    fabric_catalogue,
    fabric_fork_catalogue,
    fabric_target_lakehouse,
    fabric_mirror_lakehouse,
    fabric_initialise_catalogue,
    weaver_session,
    tmp_path,
):
    assert fabric_workspace.workspace == "PYTEST_WORKSPACE"
    session = weaver_session
    source_name, target_name = (
        fabric_target_lakehouse.name,
        fabric_mirror_lakehouse.name,
    )
    source_selector = f"{ITEM}=Lakehouse/{source_name}"
    target_selector = f"{ITEM}=Lakehouse/{target_name}"
    target_catalogue = f"Warehouse/{fabric_fork_catalogue.name}"
    resolver = session.resolver(fabric_workspace)
    fabric_initialise_catalogue()
    estate = LAKEHOUSE_JOURNEY_FIXTURE.disposable(tmp_path / "source")
    attempted = []

    def rows(name, table="Customer"):
        qualified = FabricSparkTarget(fabric_workspace.workspace, name).qualify(
            "DWG", table
        )
        return sorted(
            tuple(sorted(row.items()))
            for row in session.execute_spark_sql(
                f"SELECT * FROM {qualified}", workspace=fabric_workspace
            )
        )

    def shortcuts():
        return {s.qualified for s in resolver.onelake_shortcuts(ItemRef(target_name))}

    def dates():
        found = session.query_tsql(
            "select [Schema name] as s, [Object name] as o, "
            "convert(varchar(30), [Build datetime], 126) as built "
            "from [_].[Registry] where [Item name] = N'Sales'",
            target=WarehouseTarget(ItemRef(fabric_fork_catalogue.name)),
        )
        return {f"{row['s']}.{row['o']}": row["built"] for row in found}

    def edit(relative, old, new):
        path = estate.path / ITEM / relative
        text = path.read_text()
        changed = text.replace(old, new, 1)
        assert changed != text
        path.write_text(changed)

    def build(**options):
        return weaver.build(
            str(estate.path),
            items=[target_selector],
            catalogue=target_catalogue,
            session=session,
            **options,
        )

    def actions(step):
        return {a.action_id: a for a in step.installation_report.action_results()}

    try:
        attempted.append((source_name, fabric_catalogue.name))
        built = weaver.build(str(estate.path), items=[source_selector], session=session)
        assert built.succeeded
        weaver.load([ITEM], session=session)
        source_rows = rows(source_name)
        source_orders = rows(source_name, "Order")
        assert source_rows and source_orders

        attempted.append((target_name, fabric_fork_catalogue.name))
        mirrored = weaver.mirror(
            [target_selector],
            session=session,
            catalogue=target_catalogue,
            mirror=f"Warehouse/{fabric_catalogue.name}",
        )
        assert mirrored.status == "succeeded"
        assert {CUSTOMER, ORDER, READER, FOLDER} <= shortcuts()
        forked = dates()

        # no_impact: cloned in, its date kept, its readers still borrowed.
        edit(
            "Tables/DWG__Customer.py",
            "Primary key: CustomerId\n",
            "Primary key: CustomerId\n\nComparison exclusions: IsActive\n",
        )
        step = build(no_impact=["DWG.Customer"])
        assert step.succeeded
        done = actions(step)
        assert "materialise-Lakehouse--Sales--Tables--DWG.Customer" in done, sorted(
            done
        )
        assert any(a.startswith("runtime-") and "DWG__Customer" in a for a in done), (
            sorted(done)
        )
        assert not [
            a
            for a in done.values()
            if "DWG.NamedCustomer" in (a.resource_node_id or "")
        ]
        held = shortcuts()
        assert CUSTOMER not in held and {READER, ORDER, FOLDER} <= held
        assert rows(target_name) == source_rows
        assert dates()["Tables/DWG.Customer"] == forked["Tables/DWG.Customer"]

        # Impacted: the Folder is copied in and Order cloned, both re-dated.
        edit(
            "Files/Raw__CustomerCsv.py",
            "Description: Customer records as delivered, a single CSV.",
            "Description: Customer records as delivered, one CSV file.",
        )
        step = build()
        assert step.succeeded
        done = actions(step)
        for each in ("Files--Raw.CustomerCsv", "Tables--DWG.Order"):
            assert f"materialise-Lakehouse--Sales--{each}" in done, sorted(done)
        held = shortcuts()
        assert not {FOLDER, ORDER} & held
        assert rows(target_name, "Order") == source_orders
        after = dates()
        assert after["Files/Raw.CustomerCsv"] != forked["Files/Raw.CustomerCsv"]
        assert after["Tables/DWG.Order"] != forked["Tables/DWG.Order"]

        # The source was never written, and nothing is left to do.
        assert rows(source_name) == source_rows
        assert rows(source_name, "Order") == source_orders
        repeat = build()
        assert repeat.succeeded and not tuple(
            repeat.installation_report.action_results()
        )
    finally:
        failures = []
        for name, catalogue in reversed(attempted):
            try:
                weaver.wipe(
                    [f"Lakehouse/{name}"],
                    catalogue=f"Warehouse/{catalogue}",
                    session=session,
                    preserve_data_source=False,
                    unbind=True,
                )
            except Exception as error:  # noqa: BLE001 - reported below
                failures.append((name, str(error)))
        assert not failures, failures
