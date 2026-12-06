"""A touched mirror follows production in Fabric, by each Lakehouse path.

Build selection, table 4 (AGENTS.md): what production keeps is copied in,
and what production drops and reloads is built fresh, with no copy. A touched
mirror whose data is kept, by Prohibit rebuild or ``no_rebuild``, is copied
in and set to load; any other touched one is built fresh.

``Raw.CustomerCsv`` and ``DWG.Order`` are Prohibit rebuild here. A source
Lakehouse is built and loaded, then mirrored into a second Lakehouse. Then,
in sequence:

.. code-block:: text

    kept        DWG.Customer changes only how it compares, under no_rebuild and
                no_impact: it is copied in holding the source's rows, set to
                load, keeps its build date, and its readers stay borrowed
    impacted    Raw.CustomerCsv's description changes: the Folder is copied
                in, Pending, its date moved; impact reaches DWG.Order, copied
                in Pending with its date moved, and DWG.NamedCustomer, which
                is not Prohibit rebuild, so it is built fresh and empty

Each Table copied in is read as T2 reads T1, through the Lakehouse's SQL
analytics endpoint, and holds every source row; its Delta log names only its
own files. The source is never written, and the next Build does nothing. The
Warehouse path, CTAS, is ``test_warehouse_mirror_journey``.
"""

from __future__ import annotations

import json
import time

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
def test_a_touched_mirror_is_copied_in_or_built_fresh_as_production_would(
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

    def read_as_t2(table, expected):
        """Read a copied-in Table as T2 does, and its log for the source's files.

        T2 reads T1 through the Lakehouse's SQL analytics endpoint, which
        refuses a Delta log naming another table's files by absolute path.
        """

        refresh = resolver.start_sql_endpoint_refresh(
            ItemRef(target_name), tables=[("DWG", table)]
        )
        while not refresh["done"]:
            time.sleep(refresh["retry_after"] or 1)
            refresh = resolver.observe_sql_endpoint_refresh(refresh)
        assert not refresh.get("failed_tables"), refresh["failed_tables"]
        (counted,) = session.query_tsql(
            f"select count(*) as n from [{target_name}].[DWG].[{table}]",
            target=WarehouseTarget(ItemRef(fabric_fork_catalogue.name)),
        )
        assert counted["n"] == len(expected) > 0, (table, counted, len(expected))
        store = session.store(fabric_workspace)
        log = resolver.tables_root(ItemRef(target_name)).join(
            "DWG", table, "_delta_log"
        )
        commits = [
            store.read(entry.location).decode("utf-8")
            for entry in store.list(log)
            if entry.location.value.endswith(".json")
        ]
        assert commits, table
        files = []
        for commit in commits:
            assert fabric_target_lakehouse.id not in commit, table
            for line in commit.splitlines():
                action = json.loads(line)
                for kind in ("add", "remove"):
                    if kind in action:
                        files.append(action[kind]["path"])
                        vector = action[kind].get("deletionVector") or {}
                        assert vector.get("storageType") != "p", (table, vector)
        assert files and not [f for f in files if "://" in f or f.startswith("/")], (
            table,
            files,
        )

    def dates():
        found = session.query_tsql(
            "select [Schema name] as s, [Object name] as o, "
            "convert(varchar(30), [Build datetime], 126) as built "
            "from [_].[Registry] where [Item name] = N'Sales'",
            target=WarehouseTarget(ItemRef(fabric_fork_catalogue.name)),
        )
        return {f"{row['s']}.{row['o']}": row["built"] for row in found}

    def statuses():
        found = session.query_tsql(
            "select [Schema name] as s, [Object name] as o, [Result] as result "
            "from [_].[LoadStatus] where [Item name] = N'Sales'",
            target=WarehouseTarget(ItemRef(fabric_fork_catalogue.name)),
        )
        return {f"{row['s']}.{row['o']}": row["result"] for row in found}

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

    # Production keeps these: Prohibit rebuild, in the source and the mirror.
    for relative, header in (
        ("Files/Raw__CustomerCsv.py", 'File key: "*.csv"\n'),
        ("Tables/DWG__Order.py", "Primary key: OrderId\n"),
    ):
        edit(relative, header, header + "\nProhibit rebuild: true\n")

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
        forked, forked_status = dates(), statuses()

        # Kept and going no further: copied in, set to load, its date kept,
        # its readers still borrowed.
        edit(
            "Tables/DWG__Customer.py",
            "Primary key: CustomerId\n",
            "Primary key: CustomerId\n\nComparison exclusions: IsActive\n",
        )
        step = build(no_rebuild=["DWG.Customer"], no_impact=["DWG.Customer"])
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
        read_as_t2("Customer", source_rows)
        assert dates()["Tables/DWG.Customer"] == forked["Tables/DWG.Customer"]
        assert forked_status["Tables/DWG.Customer"] != "Pending"
        assert statuses()["Tables/DWG.Customer"] == "Pending"

        # Impacted: the Folder and Order are copied in, both re-dated and
        # Pending; NamedCustomer is built fresh.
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
        assert "materialise-Lakehouse--Sales--Tables--DWG.NamedCustomer" not in done
        held = shortcuts()
        assert not {FOLDER, ORDER, READER} & held
        assert rows(target_name, "Order") == source_orders
        read_as_t2("Order", source_orders)
        assert rows(target_name, "NamedCustomer") == []
        after, status = dates(), statuses()
        for key in (
            "Files/Raw.CustomerCsv",
            "Tables/DWG.Order",
            "Tables/DWG.NamedCustomer",
        ):
            assert after[key] != forked[key], key
            assert status[key] == "Pending", (key, status[key])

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
