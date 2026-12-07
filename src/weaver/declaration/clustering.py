"""What a Table's ``Cluster by`` header may name, and how each engine spells it.

A Lakehouse Table is clustered by Delta liquid clustering and a Warehouse
table by Fabric data clustering. Weaver allows up to four columns on both, and
neither engine clusters every type.
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping, Sequence

CLUSTER_BY = "Cluster by"

#: A Warehouse accepts four. Delta accepts more, and Weaver allows four on both.
MAX_CLUSTER_COLUMNS = 4

#: Delta gathers file statistics for a table's first 32 columns unless
#: ``delta.dataSkippingStatsColumns`` names the columns, and clusters only by
#: a column it gathers them for.
DELTA_STATS_COLUMNS = 32
DELTA_STATS_PROPERTY = "delta.dataSkippingStatsColumns"

_WAREHOUSE_UNCLUSTERABLE = frozenset({"bit", "uniqueidentifier", "varbinary"})
_DELTA_UNCLUSTERABLE = frozenset({"boolean", "bool", "binary", "variant"})
_DELTA_NESTED = ("array<", "map<", "struct<")


def _base_type(type_: str) -> str:
    return re.split(r"[\s(<]", type_.strip().lower(), maxsplit=1)[0]


def clusterable(type_: str, *, warehouse: bool) -> bool:
    """Whether the engine clusters by a column of ``type_``.

    A Warehouse refuses ``bit``, ``uniqueidentifier``, ``varbinary`` and any
    ``(max)`` length. Delta refuses ``BOOLEAN``, ``BINARY`` and ``VARIANT``.
    """

    base = _base_type(type_)
    if warehouse:
        unbounded = re.search(r"\(\s*max\s*\)", type_, re.IGNORECASE) is not None
        return base not in _WAREHOUSE_UNCLUSTERABLE and not unbounded
    return base not in _DELTA_UNCLUSTERABLE


def unclusterable_message(column: str, type_: str, *, warehouse: bool) -> str:
    engine = "Warehouse" if warehouse else "Lakehouse"
    return (
        f"{CLUSTER_BY} names {column}, and a {engine} cannot cluster by its type, "
        f"{type_}. Name a column of another type, or remove {column} from "
        f"{CLUSTER_BY}"
    )


# --- Warehouse -----------------------------------------------------------------


def _tsql_name(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


def tsql_cluster_columns(cluster_by: Sequence[str]) -> str:
    """The columns as a Warehouse lists them, and as Weaver compares them."""

    return ", ".join(_tsql_name(name) for name in cluster_by)


def tsql_cluster_clause(cluster_by: Sequence[str]) -> str:
    """`` with (cluster by (…))``, or nothing for an unclustered table."""

    if not cluster_by:
        return ""
    return f" with (cluster by ({tsql_cluster_columns(cluster_by)}))"


# --- Lakehouse -----------------------------------------------------------------


def spark_name(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def _spark_unquoted(name: str) -> str:
    if len(name) >= 2 and name.startswith("`") and name.endswith("`"):
        return name[1:-1].replace("``", "`")
    return name


def delta_clustering(detail: Mapping[str, Any]) -> tuple[str, ...]:
    """A Delta Table's clustering columns, from its ``DESCRIBE DETAIL`` row.

    Delta quotes a name that needs it, so each is unquoted to compare with a
    document's.
    """

    columns = detail.get("clusteringColumns") or ()
    if isinstance(columns, str):
        columns = json.loads(columns)
    return tuple(_spark_unquoted(str(name)) for name in columns)


def _gathers_statistics(type_: str) -> bool:
    compact = type_.strip().lower().replace(" ", "")
    return clusterable(type_, warehouse=False) and not compact.startswith(_DELTA_NESTED)


def delta_stats_columns(
    columns: Sequence[tuple[str, str]], cluster_by: Sequence[str]
) -> tuple[str, ...] | None:
    """The columns to name in ``delta.dataSkippingStatsColumns``, if any.

    ``None`` while every ``cluster_by`` column is among the first
    :data:`DELTA_STATS_COLUMNS`, where Delta gathers statistics unasked.
    Otherwise those leading columns, then the ``cluster_by`` columns beyond
    them. Delta refuses the property when it names a type it keeps no minimum
    and maximum for, so a leading column of such a type, or of a nested type,
    is left out.
    """

    names = [name for name, _type in columns]
    leading = names[:DELTA_STATS_COLUMNS]
    beyond = [name for name in cluster_by if name not in leading]
    if not beyond:
        return None
    types = dict(columns)
    indexed = [name for name in leading if _gathers_statistics(types[name])]
    return (*indexed, *beyond)


def delta_cluster_statements(
    table: str,
    cluster_by: Sequence[str],
    columns: Sequence[tuple[str, str]],
    *,
    clustered: bool = False,
) -> list[str]:
    """The Spark SQL that clusters the Delta Table ``table`` by ``cluster_by``.

    ``columns`` are the table's ``(name, type)`` pairs in order, and
    ``clustered`` says it is clustered now. An empty ``cluster_by`` removes
    the clustering. Where the statistics property has to change under a
    clustered table, its clustering is removed first, so the property never
    leaves out a column the table is clustered by.
    """

    none = f"ALTER TABLE {table} CLUSTER BY NONE"
    if not cluster_by:
        return [none]
    statements = []
    stats = delta_stats_columns(columns, cluster_by)
    if stats is not None:
        if clustered:
            statements.append(none)
        listed = ",".join(spark_name(name) for name in stats).replace("'", "\\'")
        statements.append(
            f"ALTER TABLE {table} SET TBLPROPERTIES ('{DELTA_STATS_PROPERTY}' = "
            f"'{listed}')"
        )
    statements.append(
        f"ALTER TABLE {table} CLUSTER BY "
        f"({', '.join(spark_name(name) for name in cluster_by)})"
    )
    return statements
