"""Delete a catalogue's claims for explicitly named physical targets.

A claim is the item's Installation, its dictionary and Registry rows, what it
borrows from a mirrored catalogue (Mirror), and its current runtime state
(Bookmark, LoadStatus, TestStatus). History (Log and LoadStatistic) stays unless
the caller prunes it too.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

from ..declaration.model import LAKEHOUSE, REPORT, SEMANTIC_MODEL, WAREHOUSE
from ..targets import ItemRef
from .reader import read_table
from .reconcile import prune_installation
from .render import (
    InstallationScope,
    InstallationScopes,
    TargetScopes,
    render_delete_scope,
)
from .tables import (
    CURRENT_STATE_TABLES,
    HISTORY_TABLES,
    INSTALLATION,
    LOG,
    MIRROR,
    REGISTRY,
)
from .tsql import identifier, literal, qualified_name


@dataclass(frozen=True)
class ClaimDeletion:
    targets: tuple[str, ...]
    logical_items: tuple[str, ...]
    statements: tuple[str, ...]
    before_reset: tuple[str, ...] = ()
    #: The runtime rows the deletion removes, as table name to the predicate its
    #: DELETE uses, so a count reads exactly the rows the deletion would.
    runtime: Mapping[str, str] = field(default_factory=dict)

    def to_mapping(self) -> dict[str, object]:
        return {
            "targets": list(self.targets),
            "logical_items": list(self.logical_items),
            "statements": len(self.statements),
        }


def plan_claim_deletion(
    catalogue,
    *,
    lakehouses=(),
    warehouses=(),
    semantic_models=(),
    reports=(),
    prune_log: bool = False,
) -> ClaimDeletion:
    """Render complete catalogue deletion without inspecting physical targets.

    ``prune_log`` also removes the targets' Log and LoadStatistic history.
    """

    selected = (
        {(LAKEHOUSE, ItemRef.parse(value).name) for value in lakehouses}
        | {(WAREHOUSE, ItemRef.parse(value).name) for value in warehouses}
        | {(SEMANTIC_MODEL, ItemRef.parse(value).name) for value in semantic_models}
        | {(REPORT, ItemRef.parse(value).name) for value in reports}
    )
    rows = [
        row
        for row in read_table(catalogue, INSTALLATION)
        if (str(row["item_type"]), str(row["target_name"])) in selected
    ]
    scopes = sorted(
        {
            InstallationScope(str(row["item_type"]), str(row["item_name"]))
            for row in rows
        },
        key=str,
    )
    targets = tuple(f"{item_type}/{name}" for item_type, name in sorted(selected))
    if not scopes:
        return ClaimDeletion(targets=targets, logical_items=(), statements=())

    claimed = InstallationScopes(tuple(scopes))
    # Runtime rows carry the logical item's identity, except Log, which records
    # the physical target the work ran in. Installation's own target name is
    # what a run recorded there, so the Log rows are found by it.
    # A catalogue older than a runtime table does not hold it yet, and a DELETE
    # against it would fail; it holds no rows to remove, so it is left out.
    held = tuple(
        table
        for table in CURRENT_STATE_TABLES
        if catalogue.columns_of(table) is not None
    )
    scoped = {table: claimed for table in held}
    if prune_log:
        logged = TargetScopes(
            tuple(sorted({(str(r["item_type"]), str(r["target_name"])) for r in rows}))
        )
        scoped.update(
            {
                table: logged if table is LOG else claimed
                for table in HISTORY_TABLES
                if catalogue.columns_of(table) is not None
            }
        )
    # One pass over the tables for every selected installation, rather than one
    # pass per installation: a DELETE costs a transaction whether it removes one
    # row or all of them, so the statement count is the cost.
    pruned = prune_installation(claimed)
    runtime_deletes = tuple(
        render_delete_scope(table, scope=scope) for table, scope in scoped.items()
    )
    # A catalogue holds Mirror only once it has been a mirror. Left behind, an
    # unbound item's rows would still send Health to the source it borrowed from.
    borrowed = (
        (render_delete_scope(MIRROR, scope=claimed),)
        if catalogue.columns_of(MIRROR) is not None
        else ()
    )
    # Registry goes first so nothing stays certified; runtime state follows it,
    # then what the item borrowed, the dictionaries and Installation.
    statements = (*pruned[:1], *runtime_deletes, *borrowed, *pruned[1:])
    semantic_scopes = tuple(
        scope for scope in scopes if scope.item_type == SEMANTIC_MODEL
    )
    before_reset = ()
    if semantic_scopes:
        semantic = InstallationScopes(semantic_scopes)
        before_reset = (
            render_delete_scope(REGISTRY, scope=semantic),
            *(render_delete_scope(table, scope=semantic) for table in held),
        )
    return ClaimDeletion(
        targets=targets,
        logical_items=tuple(map(str, scopes)),
        statements=statements,
        before_reset=before_reset,
        runtime={table.name: scope.predicate for table, scope in scoped.items()},
    )


def runtime_row_counts(catalogue, deletion: ClaimDeletion) -> dict[str, int]:
    """Count the runtime rows ``deletion`` removes, by table, in one query.

    Only tables the catalogue holds are in ``deletion.runtime``.
    """

    tables = {table.name: table for table in (*CURRENT_STATE_TABLES, *HISTORY_TABLES)}
    counts = {name: 0 for name in deletion.runtime}
    parts = [
        f"SELECT {literal(name)} AS {identifier('Table')}, "
        f"COUNT_BIG(*) AS {identifier('Rows')} "
        f"FROM {qualified_name(tables[name])} WHERE {predicate}"
        for name, predicate in deletion.runtime.items()
    ]
    if parts:
        for row in catalogue.rows("\nUNION ALL\n".join(parts)):
            counts[str(row["Table"])] = int(row["Rows"] or 0)
    return counts


def unbind_targets(
    catalogue,
    *,
    lakehouses=(),
    warehouses=(),
    semantic_models=(),
    reports=(),
    prune_log: bool = False,
) -> ClaimDeletion:
    """Execute target-directed catalogue deletion and touch no physical target."""

    result = plan_claim_deletion(
        catalogue,
        lakehouses=lakehouses,
        warehouses=warehouses,
        semantic_models=semantic_models,
        reports=reports,
        prune_log=prune_log,
    )
    for statement in result.statements:
        catalogue.execute(statement)
    return result
