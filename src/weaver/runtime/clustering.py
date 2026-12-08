"""Make a Lakehouse Table's clustering match its ``_.KeyDictionary`` row.

A load does this before it reads, and a reload after it empties the Table.
The catalogue the load runs against holds the row; ``DESCRIBE DETAIL`` says
what the Table is clustered by now. A Table with no ``Cluster by`` row is not
read at all.
"""

from __future__ import annotations

from typing import Sequence

from ..declaration.clustering import (
    clusterable,
    delta_cluster_statements,
    delta_clustering,
    unclusterable_message,
)
from .load_result import REPAIRED_CLUSTERING


def reconcile_clustering(
    spark, table: str, cluster_by: Sequence[str]
) -> tuple[str | None, str | None]:
    """Cluster the Delta Table ``table`` by ``cluster_by`` where it is not.

    Returns what a load result carries: ``repaired`` where the clustering was
    changed, or ``repair_error`` where it could not be. A Table already
    clustered by ``cluster_by``, in that order, costs one ``DESCRIBE DETAIL``
    and returns neither.

    The clustering is set, or removed where ``cluster_by`` is empty, and a
    newly clustered Table is rewritten into its layout: ``OPTIMIZE``, or
    ``OPTIMIZE … FULL`` where it was clustered by other columns, which a
    plain ``OPTIMIZE`` leaves in their old layout. Removing clustering
    rewrites nothing.

    Clustering changes no row and no query result, so a failure is returned
    and never raised: the load goes on.
    """

    wanted = tuple(cluster_by)
    try:
        detail = spark.sql(f"DESCRIBE DETAIL {table}").collect()
        current = delta_clustering(detail[0].asDict() if detail else {})
        if current == wanted:
            return None, None
        columns = (
            [
                (field.name, field.dataType.simpleString())
                for field in spark.table(table).schema.fields
            ]
            if wanted
            else []
        )
        types = dict(columns)
        missing = [name for name in wanted if name not in types]
        if missing:
            return None, (
                f"{table} could not be clustered by ({', '.join(wanted)}): "
                f"it has no column {', '.join(missing)}"
            )
        for name in wanted:
            if not clusterable(types[name], warehouse=False):
                return None, (
                    f"{table} could not be clustered by ({', '.join(wanted)}): "
                    f"{unclusterable_message(name, types[name], warehouse=False)}"
                )
        for statement in delta_cluster_statements(
            table, wanted, columns, clustered=bool(current)
        ):
            spark.sql(statement)
        if wanted:
            spark.sql(f"OPTIMIZE {table} FULL" if current else f"OPTIMIZE {table}")
    except Exception as exc:  # noqa: BLE001 - a layout change must not fail a load
        change = (
            f"could not be clustered by ({', '.join(wanted)})"
            if wanted
            else "could not have its clustering removed"
        )
        return None, f"{table} {change}: {type(exc).__name__}: {exc}"[:4000]
    return REPAIRED_CLUSTERING, None


__all__ = ["reconcile_clustering"]
