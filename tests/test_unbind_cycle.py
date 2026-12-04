"""Explicit unbind is target-directed and never inspects target existence."""

from __future__ import annotations

import re
import sqlite3

import pytest
from support.weaver_test import weaver_test

from weaver.catalogue.tables import (
    BORROWED_TABLES,
    INSTALLATION,
    MIRROR,
    RUNTIME_TABLES,
)
from weaver.catalogue.tsql import qualified_name
from weaver.catalogue.unbind import (
    plan_claim_deletion,
    runtime_row_counts,
    unbind_targets,
)

_RUNTIME = {
    qualified_name(table): table for table in (*RUNTIME_TABLES, *BORROWED_TABLES)
}


def _sqlite(statement: str) -> str:
    """The catalogue's T-SQL predicates, as SQLite reads them."""

    return re.sub(r"\bN'", "'", statement)


class _Catalogue:
    """A catalogue holding Installation rows and recording what it is told.

    Runtime tables and Mirror live in SQLite under the ``_`` schema, so the
    counts and deletes an unbind renders run against real rows.
    """

    def __init__(self, rows, runtime=None, missing=()):
        self._rows = rows
        self.missing = {table.name for table in missing}
        self.executed = []
        self.runtime = sqlite3.connect(":memory:")
        self.runtime.execute("ATTACH ':memory:' AS [_]")
        for name, table in _RUNTIME.items():
            columns = ", ".join(
                f"[{table.public_name_of(column)}]" for column in table.column_names
            )
            self.runtime.execute(f"CREATE TABLE {name} ({columns})")
        for table, held in (runtime or {}).items():
            for row in held:
                names = ", ".join(f"[{table.public_name_of(c)}]" for c in row)
                marks = ", ".join("?" for _ in row)
                self.runtime.execute(
                    f"INSERT INTO {qualified_name(table)} ({names}) VALUES ({marks})",
                    tuple(row.values()),
                )

    def columns_of(self, table):
        if table.name in self.missing:
            return None
        return {
            table.public_name_of(name).casefold(): table.public_name_of(name)
            for name in table.physical_columns
        }

    def rows(self, statement):
        if "COUNT(" in statement.upper() or "COUNT_BIG(" in statement.upper():
            cursor = self.runtime.execute(
                _sqlite(statement).replace("COUNT_BIG(*)", "COUNT(*)")
            )
            return [{"Table": name, "Rows": rows} for name, rows in cursor]
        return [
            {name: row.get(name) for name in INSTALLATION.column_names}
            for row in self._rows
        ]

    def execute(self, statement):
        self.executed.append(statement)
        if statement.split("\n", 1)[0].removeprefix("DELETE FROM ") in _RUNTIME:
            self.runtime.execute(_sqlite(statement))

    def held(self, table, column="item_name"):
        """The values of ``column`` across ``table``'s remaining rows, sorted."""

        public = table.public_name_of(column)
        found = self.runtime.execute(f"SELECT [{public}] FROM {qualified_name(table)}")
        return sorted(value for (value,) in found)


ROWS = (
    {
        "item_type": "Lakehouse",
        "item_name": "Sales",
        "target_name": "Sales_Dev",
        "weaver_version": "1",
        "signature": "a",
    },
    {
        "item_type": "Lakehouse",
        "item_name": "Inventory",
        "target_name": "Inventory_Dev",
        "weaver_version": "1",
        "signature": "b",
    },
)


@weaver_test()
def test_plan_claim_deletion_selects_by_physical_target_and_orders_dependent_deletes():
    catalogue = _Catalogue(ROWS)
    result = plan_claim_deletion(catalogue, lakehouses=("Sales_Dev",))

    assert result.targets == ("Lakehouse/Sales_Dev",)
    assert result.logical_items == ("Lakehouse/Sales",)
    assert "Registry" in result.statements[0]
    assert all("Inventory" not in statement for statement in result.statements)
    assert catalogue.executed == []


@weaver_test()
def test_unbind_executes_only_catalogue_dml_without_a_physical_target_client():
    catalogue = _Catalogue(ROWS)
    result = unbind_targets(catalogue, lakehouses=("Sales_Dev",))

    assert tuple(catalogue.executed) == result.statements
    assert len(catalogue.executed) > 2


# --- what an unbind costs -----------------------------------------------------
#
# A DELETE is a Delta transaction that rewrites files, and it costs seconds
# whether it removes one row or a thousand. So the statement count is the
# cost, and against a real Fabric workspace it was the largest single thing in
# the development loop: a wipe of the Weaver Example estate spent about 105
# seconds in one Livy call, almost all of it transaction overhead on thirty-odd
# tiny deletes.


@weaver_test()
def test_every_installation_is_removed_in_one_pass_over_the_tables():
    """One statement per table, not one per table per installation."""

    from weaver.catalogue.reconcile import prune_installation
    from weaver.catalogue.render import InstallationScope, InstallationScopes

    scopes = tuple(
        InstallationScope(item_type, name)
        for item_type, name in (
            ("Lakehouse", "Sales"),
            ("Warehouse", "Reporting"),
            ("Lakehouse", "_weaver"),
        )
    )

    one_at_a_time = sum(len(prune_installation(scope)) for scope in scopes)
    together = prune_installation(InstallationScopes(scopes))

    assert len(together) == one_at_a_time // len(scopes)
    assert len(together) == len(set(together)), "a table was addressed twice"


@weaver_test()
def test_the_combined_delete_names_every_installation_and_no_others():
    """The predicate is a bounded address. `WHERE` with no predicate, or one
    that reassociates, is every row in the catalogue."""

    from weaver.catalogue.reconcile import prune_installation
    from weaver.catalogue.render import InstallationScope, InstallationScopes

    scopes = InstallationScopes(
        (
            InstallationScope("Lakehouse", "Sales"),
            InstallationScope("Warehouse", "Reporting"),
        )
    )

    for statement in prune_installation(scopes):
        where = statement.split("WHERE", 1)[1]
        assert "'Sales'" in where and "'Reporting'" in where
        # Outer parentheses around the OR: without them a later `AND` would
        # reassociate and the delete would widen.
        assert where.strip().startswith("((")


@weaver_test()
def test_removing_nothing_renders_nothing():
    """An empty selection must not become a `DELETE` with no predicate."""

    from weaver.catalogue.unbind import plan_claim_deletion

    result = plan_claim_deletion(_Catalogue(()), lakehouses=(), warehouses=())

    assert result.statements == ()


@weaver_test()
def test_an_unbound_item_loses_its_lineage_rows_with_the_rest():
    """Between Registry and Installation, scoped to the item alone.

    A wipe that keeps the catalogue removes its targets' claims the same way.
    """

    result = plan_claim_deletion(_Catalogue(ROWS), lakehouses=("Sales_Dev",))

    tables = [statement.split("\n", 1)[0] for statement in result.statements]
    node = tables.index("DELETE FROM [_].[LineageNode]")
    edge = tables.index("DELETE FROM [_].[LineageEdge]")
    assert "Registry" in tables[0]
    assert "Installation" in tables[-1]
    assert 0 < min(node, edge) and max(node, edge) < len(tables) - 1
    for index in (node, edge):
        assert "N'Sales'" in result.statements[index]
        assert "Inventory" not in result.statements[index]


# --- runtime state ------------------------------------------------------------


def _runtime_rows():
    """Runtime rows for Sales and Inventory, and for a Warehouse that shares
    Sales' names: a Warehouse/Sales item installed in Warehouse/Sales_Dev."""

    from weaver.catalogue.tables import (
        BOOKMARK,
        LOAD_STATISTIC,
        LOAD_STATUS,
        LOG,
        TEST_STATUS,
    )

    def scoped(item_type, item):
        return {
            "item_type": item_type,
            "item_name": item,
            "schema_name": "dbo",
            "object_name": "Orders",
        }

    owners = (
        ("Lakehouse", "Sales"),
        ("Lakehouse", "Inventory"),
        ("Warehouse", "Sales"),
    )
    targets = (
        ("Lakehouse", "Sales_Dev"),
        ("Lakehouse", "Inventory_Dev"),
        ("Warehouse", "Sales_Dev"),
    )
    return {
        BOOKMARK: [scoped(*owner) for owner in owners],
        LOAD_STATUS: [scoped(*owner) for owner in owners for _ in range(2)],
        TEST_STATUS: [{**scoped(*owner), "result": "failed"} for owner in owners],
        LOAD_STATISTIC: [
            {**scoped(*owner), "load_statistic_sk": f"{owner}{n}"}
            for owner in owners
            for n in range(3)
        ],
        LOG: [
            {
                "log_sk": f"{target}{n}",
                "target_type": kind,
                "target_name": target,
                "object_name": "Orders",
            }
            for kind, target in targets
            for n in range(4)
        ],
    }


@weaver_test()
def test_an_unbind_removes_the_items_current_state_and_keeps_its_history():
    from weaver.catalogue.tables import (
        BOOKMARK,
        LOAD_STATISTIC,
        LOAD_STATUS,
        LOG,
        TEST_STATUS,
    )

    catalogue = _Catalogue(ROWS, _runtime_rows())
    result = unbind_targets(catalogue, lakehouses=("Sales_Dev",))

    assert set(result.runtime) == {"Bookmark", "LoadStatus", "TestStatus"}
    for table in (BOOKMARK, TEST_STATUS):
        assert catalogue.held(table) == ["Inventory", "Sales"]
        assert catalogue.held(table, "item_type") == ["Lakehouse", "Warehouse"]
    assert catalogue.held(LOAD_STATUS) == ["Inventory"] * 2 + ["Sales"] * 2
    # History stays by default, the unbound item's included.
    assert len(catalogue.held(LOAD_STATISTIC)) == 9
    assert len(catalogue.held(LOG, "target_name")) == 12


@weaver_test()
def test_prune_log_also_removes_the_items_history_and_no_other():
    from weaver.catalogue.tables import LOAD_STATISTIC, LOG

    catalogue = _Catalogue(ROWS, _runtime_rows())
    result = unbind_targets(catalogue, lakehouses=("Sales_Dev",), prune_log=True)

    assert set(result.runtime) == {
        "Bookmark",
        "LoadStatus",
        "TestStatus",
        "Log",
        "LoadStatistic",
    }
    assert catalogue.held(LOAD_STATISTIC) == ["Inventory"] * 3 + ["Sales"] * 3
    assert catalogue.held(LOAD_STATISTIC, "item_type") == (
        ["Lakehouse"] * 3 + ["Warehouse"] * 3
    )
    # Log names the physical target: the Warehouse that shares the name stays.
    assert (
        catalogue.held(LOG, "target_name") == ["Inventory_Dev"] * 4 + ["Sales_Dev"] * 4
    )
    assert catalogue.held(LOG, "target_type") == ["Lakehouse"] * 4 + ["Warehouse"] * 4


@weaver_test()
def test_runtime_counts_are_the_rows_the_deletes_remove():
    for prune_log, expected in (
        (False, {"Bookmark": 1, "LoadStatus": 2, "TestStatus": 1}),
        (
            True,
            {
                "Bookmark": 1,
                "LoadStatus": 2,
                "TestStatus": 1,
                "Log": 4,
                "LoadStatistic": 3,
            },
        ),
    ):
        catalogue = _Catalogue(ROWS, _runtime_rows())
        planned = plan_claim_deletion(
            catalogue, lakehouses=("Sales_Dev",), prune_log=prune_log
        )
        before = runtime_row_counts(catalogue, planned)
        for statement in planned.statements:
            catalogue.execute(statement)
        after = runtime_row_counts(catalogue, planned)
        assert before == expected
        assert after == {name: 0 for name in expected}


@weaver_test()
def test_runtime_rows_registry_follows_and_installation_stays_last():
    result = plan_claim_deletion(
        _Catalogue(ROWS), lakehouses=("Sales_Dev",), prune_log=True
    )

    tables = [statement.split("\n", 1)[0] for statement in result.statements]
    assert tables[0] == "DELETE FROM [_].[Registry]"
    assert tables[-1] == "DELETE FROM [_].[Installation]"
    assert tables[1:6] == [
        "DELETE FROM [_].[Bookmark]",
        "DELETE FROM [_].[LoadStatus]",
        "DELETE FROM [_].[TestStatus]",
        "DELETE FROM [_].[Log]",
        "DELETE FROM [_].[LoadStatistic]",
    ]
    assert len(tables) == len(set(tables))


@weaver_test()
def test_a_semantic_model_clears_its_current_state_before_the_reset_as_before():
    from weaver.catalogue.tables import BOOKMARK, LOAD_STATUS, TEST_STATUS

    rows = (
        *ROWS,
        {"item_type": "SemanticModel", "item_name": "Model", "target_name": "Model"},
    )
    runtime = {
        table: [
            {
                "item_type": item_type,
                "item_name": item,
                "schema_name": "dbo",
                "object_name": "Orders",
            }
            for item_type, item in (("SemanticModel", "Model"), ("Lakehouse", "Sales"))
        ]
        for table in (BOOKMARK, LOAD_STATUS, TEST_STATUS)
    }
    catalogue = _Catalogue(rows, runtime)
    result = plan_claim_deletion(catalogue, semantic_models=("Model",))

    assert [s.split("\n", 1)[0] for s in result.before_reset] == [
        "DELETE FROM [_].[Registry]",
        "DELETE FROM [_].[Bookmark]",
        "DELETE FROM [_].[LoadStatus]",
        "DELETE FROM [_].[TestStatus]",
    ]
    for statement in result.before_reset:
        catalogue.execute(statement)
    for table in (BOOKMARK, LOAD_STATUS, TEST_STATUS):
        assert catalogue.held(table) == ["Sales"]
    assert runtime_row_counts(catalogue, result) == {
        "Bookmark": 0,
        "LoadStatus": 0,
        "TestStatus": 0,
    }


@weaver_test()
def test_an_older_catalogue_without_current_state_tables_still_unbinds():
    """Bookmark, LoadStatus and TestStatus were introduced after the first
    catalogues, so an unbind names no table the catalogue does not hold."""

    from weaver.catalogue.tables import (
        BOOKMARK,
        LOAD_STATISTIC,
        LOAD_STATUS,
        LOG,
        TEST_STATUS,
    )

    absent = (BOOKMARK, LOAD_STATUS, TEST_STATUS)
    runtime = {
        table: rows for table, rows in _runtime_rows().items() if table not in absent
    }
    catalogue = _Catalogue(ROWS, runtime, missing=absent)
    planned = plan_claim_deletion(catalogue, lakehouses=("Sales_Dev",), prune_log=True)

    assert set(planned.runtime) == {"Log", "LoadStatistic"}
    assert runtime_row_counts(catalogue, planned) == {"Log": 4, "LoadStatistic": 3}
    for statement in planned.statements:
        catalogue.execute(statement)
    tables = [statement.split("\n", 1)[0] for statement in planned.statements]
    for table in absent:
        assert f"DELETE FROM [_].[{table.name}]" not in tables
    assert "DELETE FROM [_].[Installation]" in tables
    assert catalogue.held(LOAD_STATISTIC, "item_type") == (
        ["Lakehouse"] * 3 + ["Warehouse"] * 3
    )
    assert "Sales_Dev" in catalogue.held(LOG, "target_name")  # the Warehouse's
    assert catalogue.held(LOG, "target_type").count("Lakehouse") == 4


# --- what a mirrored item borrowed --------------------------------------------


def _mirror_rows():
    return {
        MIRROR: [
            {
                "item_type": item_type,
                "item_name": item,
                "schema_name": "dbo",
                "object_name": name,
            }
            for item_type, item, name in (
                ("Lakehouse", "Sales", "Orders"),
                ("Lakehouse", "Sales", "Returns"),
                ("Lakehouse", "Inventory", "Orders"),
                ("Warehouse", "Sales", "Orders"),
            )
        ]
    }


@weaver_test()
def test_an_unbind_removes_what_a_mirrored_item_borrowed_and_no_other():
    """Left behind, the rows would still send Health to the mirrored source."""

    catalogue = _Catalogue(ROWS, _mirror_rows())
    result = unbind_targets(catalogue, lakehouses=("Sales_Dev",))

    tables = [statement.split("\n", 1)[0] for statement in result.statements]
    assert tables.index("DELETE FROM [_].[Mirror]") < tables.index(
        "DELETE FROM [_].[Installation]"
    )
    assert catalogue.held(MIRROR) == ["Inventory", "Sales"]
    assert catalogue.held(MIRROR, "item_type") == ["Lakehouse", "Warehouse"]
    # Mirror is a claim, not runtime state: the plan counts no rows of it.
    assert "Mirror" not in result.runtime


@weaver_test()
def test_a_catalogue_that_was_never_a_mirror_deletes_no_mirror_rows():
    catalogue = _Catalogue(ROWS, missing=(MIRROR,))
    result = plan_claim_deletion(catalogue, lakehouses=("Sales_Dev",))

    assert not any("[_].[Mirror]" in statement for statement in result.statements)


@weaver_test()
@pytest.mark.parametrize("prune_log", [False, True])
def test_an_unbind_keeps_the_build_policies_the_catalogue_applied(prune_log):
    """A policy applies once per catalogue, so an item bound again later does
    not rebuild under a policy it already ran. Wipe UNBIND shares this plan."""

    catalogue = _Catalogue(ROWS, _runtime_rows())
    result = plan_claim_deletion(
        catalogue, lakehouses=("Sales_Dev",), prune_log=prune_log
    )

    assert not any("[BuildPolicy]" in statement for statement in result.statements)
    assert "BuildPolicy" not in result.runtime
