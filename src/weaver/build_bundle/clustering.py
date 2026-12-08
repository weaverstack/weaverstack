"""What a Build says about a kept Table whose ``Cluster by`` changes.

``Cluster by`` is outside every signature
(:func:`weaver.declaration.source.signed_hash`), so a document that differs
only in it is not a changed document and Build selection never sees it. A
Build creates a new Table clustered and publishes each Table's clustering as
its ``Cluster by`` row in ``_.KeyDictionary``. It never clusters an installed
Table: the Table's next load compares the row with the Table and changes it
(``_.[Reconcile keys]`` on a Warehouse, :mod:`weaver.runtime.clustering` on a
Lakehouse).

A dry run therefore says, for each installed Table whose row this Build
changes, what its next load will do. Planning compares the document with the
row, from catalogue rows already in memory, and reads nothing from the table.
"""

from __future__ import annotations

from ..declaration.metadata import TABLE
from ..declaration.model import LAKEHOUSE, WAREHOUSE
from ..dry_run import UPDATED
from .effects import CONTENT_KEPT, PlannedEffect


def clustering_effects(
    repository, catalogue, selection, *, documents, target_by_item
) -> tuple[PlannedEffect, ...]:
    """One effect per installed Table whose clustering row this Build changes.

    ``documents`` are the selected items' documents. A Table the Build creates
    or rebuilds is created clustered, and a mirror that stays borrowed is
    never loaded, so neither is named. A mirror the Build copies in keeps its
    data, clustered as its source is, so it is named like a kept Table. A
    document with no ``Cluster by`` header publishes no row and leaves the
    Table as it is. A Table with no row yet is taken as not clustered.
    """

    created = set(selection.selected_for_build) - set(selection.kept_data)
    borrowed = set(catalogue.mirrors) - set(selection.deregistered)
    effects = []
    for identity in sorted(documents, key=str):
        source = repository.source_documents.get(identity)
        if (
            getattr(source, "kind", None) != TABLE
            or identity.item.item_type not in (LAKEHOUSE, WAREHOUSE)
            or identity not in catalogue.registered
            or identity in created
            or identity in borrowed
            or not source.document.declares_cluster_by
        ):
            continue
        declared = tuple(source.document.cluster_by)
        if declared == (catalogue.clustering(identity) or ()):
            continue
        target = target_by_item[identity.item]
        effects.append(
            PlannedEffect(
                target.id,
                UPDATED,
                "table",
                identity.object_id.qualified,
                clustering_detail(declared, warehouse=target.kind == "warehouse"),
            )
        )
    return tuple(effects)


def clustering_detail(columns, *, warehouse: bool) -> str:
    """``clustered by A, B at its next load; content kept``, as a dry run says it.

    A Warehouse clusters a table by copying it, and the text says so.
    """

    named = ", ".join(columns)
    if warehouse:
        how = (
            f"copied into a table clustered by {named}"
            if columns
            else "copied into a table that is not clustered"
        )
    else:
        how = f"clustered by {named}" if columns else "clustering removed"
    return f"{how} at its next load; {CONTENT_KEPT}"
