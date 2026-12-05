"""``no_impact`` materialises a changed mirrored Delta Table in Fabric.

Rule 3 of the specification: a mirrored (borrowed) object that changed and
that ``no_impact`` alone names is materialised exactly as an edited borrowed
Prohibit rebuild object is, and its readers are not impacted. It is never
refused for being mirrored.

A source Lakehouse is built and loaded, then mirrored into a second
Lakehouse. ``DWG.Customer`` changes only how it compares, and the mirror's
Build names it in ``no_impact``. It becomes a real local Delta Table holding
the source's rows, its new module is deployed, its reader ``DWG.NamedCustomer``
stays a shortcut nothing touched, the source is never written, and the next
Build of the same code does nothing.
"""

from __future__ import annotations

from support.build_envs import LAKEHOUSE_JOURNEY_FIXTURE
from support.weaver_test import weaver_test

import weaver
from weaver.spark import FabricSparkTarget
from weaver.targets import ItemRef

ITEM = "Lakehouse/Sales"
SUBJECT = "Tables/DWG/Customer"
READER = "Tables/DWG/NamedCustomer"


@weaver_test(remote=True, resources={"rest", "tds", "livy", "onelake"})
def test_rule_3_no_impact_materialises_a_changed_mirrored_delta_table(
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

    def rows(name):
        qualified = FabricSparkTarget(fabric_workspace.workspace, name).qualify(
            "DWG", "Customer"
        )
        return sorted(
            tuple(sorted(row.items()))
            for row in session.execute_spark_sql(
                f"SELECT * FROM {qualified}", workspace=fabric_workspace
            )
        )

    def shortcuts():
        return {s.qualified for s in resolver.onelake_shortcuts(ItemRef(target_name))}

    try:
        attempted.append((source_name, fabric_catalogue.name))
        built = weaver.build(str(estate.path), items=[source_selector], session=session)
        assert built.succeeded
        weaver.load([ITEM], session=session)
        source_rows = rows(source_name)
        assert source_rows

        attempted.append((target_name, fabric_fork_catalogue.name))
        mirrored = weaver.mirror(
            [target_selector],
            session=session,
            catalogue=target_catalogue,
            mirror=f"Warehouse/{fabric_catalogue.name}",
        )
        assert mirrored.status == "succeeded"
        assert {SUBJECT, READER} <= shortcuts()

        path = estate.path / ITEM / "Tables/DWG__Customer.py"
        text = path.read_text()
        changed = text.replace(
            "Primary key: CustomerId\n",
            "Primary key: CustomerId\n\nComparison exclusions: IsActive\n",
            1,
        )
        assert changed != text
        path.write_text(changed)

        step = weaver.build(
            str(estate.path),
            items=[target_selector],
            catalogue=target_catalogue,
            session=session,
            no_impact=["DWG.Customer"],
        )
        assert step.succeeded
        assert "Lakehouse/Sales/Tables/DWG.Customer" in map(
            str, step.selection.materialised
        )
        actions = {a.action_id: a for a in step.installation_report.action_results()}
        assert any(a.startswith("materialise-") for a in actions), sorted(actions)
        assert any(
            a.startswith("runtime-") and "DWG__Customer" in a for a in actions
        ), sorted(actions)
        # The reader was not impacted: still borrowed, and nothing acted on it.
        assert not [
            a
            for a in actions.values()
            if "DWG.NamedCustomer" in (a.resource_node_id or "")
        ]
        held = shortcuts()
        assert SUBJECT not in held and READER in held
        # Its rows are kept: the materialised copy holds the source's rows, and
        # the source is unchanged.
        assert rows(target_name) == source_rows
        assert rows(source_name) == source_rows

        repeat = weaver.build(
            str(estate.path),
            items=[target_selector],
            catalogue=target_catalogue,
            session=session,
        )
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
