"""Read the runtime history that matches current state.

``_.LoadStatus`` has one current row per loadable object. ``_.LoadStatistic`` is
historical, so reads are bounded to matching workflow and object identities.
Blocked loads have status but no statistic. The statistics travel with the
catalogue's other tables in one request.

``_.Log`` is historical too, and it names a physical target rather than a
logical item. Its rows behind a current ``_.LoadStatus`` or ``_.TestStatus``
row that did not settle cleanly are the evidence Health reports with a
finding. They are read on demand, once current state is in memory: each such
status row is resolved to the target its run logged against, through
``_.Installation`` or, for a mirrored object, the source ``_.Mirror`` names,
and one query asks for exactly those rows. Where every current status settled
cleanly, ``_.Log`` is not read.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from .reader import read_tables, table_query
from .render import Row
from .tables import (
    INSTALLATION,
    LOAD_STATISTIC,
    LOAD_STATUS,
    LOG,
    MIRROR,
    PENDING,
    SCOPE_ITEM_NAME,
    SCOPE_ITEM_TYPE,
    SKIPPED,
    SUCCEEDED,
    TEST_STATUS,
)
from .tsql import identifier, qualified_name, typed_literal

# Workflow and object identity together select one object's load execution.
_MATCH = ("workflow_id", "item_type", "item_name", "schema_name", "object_name")

_STATISTIC_ORDER = ("item_type", "item_name", "schema_name", "object_name")

_STATUS = "weaver_status"

#: The columns one ``_.Log`` row is asked for by, in key order.
_LOG_KEY = (
    "task_type",
    "workflow_id",
    "target_type",
    "target_name",
    "schema_name",
    "object_name",
)

#: Within one object's rows, the last is the latest attempt. ``log_sk`` is a
#: random surrogate, so it only settles a tie between equal instants.
_LOG_ORDER = (
    "workflow_id",
    "schema_name",
    "object_name",
    "completed_datetime",
    "started_datetime",
    "log_sk",
)

#: The ``Task type`` each status table's work is logged under.
_LOGGED_AS = ((LOAD_STATUS, "load"), (TEST_STATUS, "test"))

#: Current results with nothing to explain: clean work, and work not yet run.
_SETTLED = frozenset({SUCCEEDED, SKIPPED, PENDING})

STATISTICS = "statistics"

#: ``(item type, item name, schema, object)``, item parts casefolded.
ObjectKey = tuple[str, str, str, str]
#: ``(target type, target name)`` as a run logs them.
LoggedTarget = tuple[str, str]


@dataclass(frozen=True)
class LoadHistory:
    """The statistics behind current load state, and the ``_.Log`` evidence
    behind current load and test state that did not settle cleanly."""

    statistics: tuple[Row, ...] = ()
    evidence: tuple[Row, ...] = ()


def history_reads(catalogue: Any) -> dict | None:
    """The bounded reads that travel with the catalogue's tables, as
    ``(table, statement)`` by name.

    ``None`` while the catalogue has no ``_.LoadStatus``.
    """

    if catalogue.columns_of(LOAD_STATUS) is None:
        return None
    return {
        STATISTICS: (
            LOAD_STATISTIC,
            table_query(
                catalogue,
                LOAD_STATISTIC,
                predicate=_matches_current_state(),
                order=_STATISTIC_ORDER,
            ),
        ),
    }


def load_history_from(read, *, evidence: tuple[Row, ...] = ()) -> LoadHistory:
    return LoadHistory(statistics=read[STATISTICS], evidence=evidence)


def read_load_history(catalogue: Any) -> LoadHistory | None:
    """The statistics behind current load state.

    ``None`` while the catalogue has no ``_.LoadStatus``. Evidence needs
    current state in memory; :func:`read_evidence` reads it from there.
    """

    reads = history_reads(catalogue)
    if reads is None:
        return None
    return load_history_from(read_tables(catalogue, (), bounded=reads))


def read_evidence(
    catalogue: Any,
    read: Mapping[str, Iterable[Row]],
    *,
    targets: Mapping[ObjectKey, LoggedTarget] | None = None,
) -> tuple[Row, ...]:
    """The ``_.Log`` rows behind current state that did not settle cleanly.

    ``read`` holds the catalogue's rows by table name. A status row's target is
    the one ``targets`` gives its object, else the target its item's
    ``_.Installation`` row binds. An object ``_.Mirror`` records is skipped:
    its runs are logged in the catalogue it mirrors, which is read with
    ``targets`` naming the source. Issues no statement when nothing is
    unsettled.
    """

    if catalogue.columns_of(LOG) is None:
        return ()
    keys = sorted(_unsettled(read, targets or {}))
    if not keys:
        return ()
    statement = table_query(
        catalogue, LOG, predicate=_evidence_predicate(keys), order=_LOG_ORDER
    )
    if statement is None:
        return ()
    return read_tables(catalogue, (), bounded={"evidence": (LOG, statement)})[
        "evidence"
    ]


def _unsettled(read, targets) -> set[tuple]:
    installed = {
        _item(row): (str(row.get(SCOPE_ITEM_TYPE)), str(row.get("target_name")))
        for row in read.get(INSTALLATION.name, ())
        if row.get("target_name")
    }
    mirrored = {_object(row) for row in read.get(MIRROR.name, ())}
    keys: set[tuple] = set()
    for table, task in _LOGGED_AS:
        for row in read.get(table.name, ()):
            if str(row.get("result") or "") in _SETTLED or not row.get("workflow_id"):
                continue
            key = _object(row)
            target = targets.get(key)
            if target is None:
                if key in mirrored:
                    continue
                target = installed.get(key[:2])
            if target is None:
                continue
            keys.add(
                (
                    task,
                    str(row["workflow_id"]),
                    *target,
                    str(row.get("schema_name") or ""),
                    str(row.get("object_name") or ""),
                )
            )
    return keys


def _item(row) -> tuple[str, str]:
    return (
        str(row.get(SCOPE_ITEM_TYPE) or "").casefold(),
        str(row.get(SCOPE_ITEM_NAME) or "").casefold(),
    )


def _object(row) -> ObjectKey:
    return (
        *_item(row),
        str(row.get("schema_name") or ""),
        str(row.get("object_name") or ""),
    )


def _matches_current_state() -> str:
    status = identifier(_STATUS)
    conditions = " AND ".join(
        f"{status}.{identifier(LOAD_STATUS.public_name_of(name))} "
        f"= {qualified_name(LOAD_STATISTIC)}."
        f"{identifier(LOAD_STATISTIC.public_name_of(name))}"
        for name in _MATCH
    )
    return (
        f"EXISTS (SELECT 1 FROM {qualified_name(LOAD_STATUS)} AS {status} "
        f"WHERE {conditions})"
    )


def _evidence_predicate(keys) -> str:
    """Rows logged against exactly these keys that did not succeed."""

    def equals(name: str, value: str) -> str:
        column = identifier(LOG.public_name_of(name))
        return f"{column} = {typed_literal(value, LOG.column(name))}"

    wanted = " OR ".join(
        "("
        + " AND ".join(equals(name, value) for name, value in zip(_LOG_KEY, key))
        + ")"
        for key in keys
    )
    result = LOG.column("result")
    clean = ", ".join(typed_literal(each, result) for each in (SUCCEEDED, SKIPPED))
    return f"{identifier(LOG.public_name_of('result'))} NOT IN ({clean}) AND ({wanted})"


__all__ = [
    "LoadHistory",
    "STATISTICS",
    "history_reads",
    "load_history_from",
    "read_evidence",
    "read_load_history",
]
