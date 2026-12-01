"""Read the runtime history that matches current state.

``_.LoadStatus`` has one current row per loadable object. ``_.LoadStatistic`` is
historical, so reads are bounded to matching workflow and object identities.
Blocked loads have status but no statistic.

``_.Log`` is historical too. Its rows behind a current ``_.LoadStatus`` or
``_.TestStatus`` row that did not settle cleanly, or that recorded reading a
failed load's last published state, are the evidence Health reports with a
finding. Both reads travel with the catalogue's other tables in one request.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .reader import read_tables, table_query
from .render import Row
from .tables import LOAD_STATISTIC, LOAD_STATUS, LOG, SKIPPED, SUCCEEDED, TEST_STATUS
from .tsql import identifier, qualified_name, typed_literal

# Workflow and object identity together select one object's load execution.
_MATCH = ("workflow_id", "item_type", "item_name", "schema_name", "object_name")

_STATISTIC_ORDER = ("item_type", "item_name", "schema_name", "object_name")

_STATUS = "weaver_status"

#: ``_.Log`` names no logical item, so its rows are matched on workflow and
#: object; the reader tells two items' rows apart by their physical target.
_LOG_MATCH = ("workflow_id", "schema_name", "object_name")

_LOG_ORDER = ("workflow_id", "schema_name", "object_name", "log_sk")

#: The ``Task type`` each status table's work is logged under.
_LOGGED_AS = ((LOAD_STATUS, "load"), (TEST_STATUS, "test"))

#: The warning a run records against a load that read a failed load's last
#: published state. It is :data:`weaver.health.LOAD_ANCESTOR_UNESTABLISHED`;
#: the catalogue package does not import Health.
_STALE_INPUT = "load_ancestor_unestablished"

STATISTICS = "statistics"
EVIDENCE = "evidence"


@dataclass(frozen=True)
class LoadHistory:
    """The statistics behind current load state, and the ``_.Log`` evidence
    behind current load and test state that did not settle cleanly."""

    statistics: tuple[Row, ...] = ()
    evidence: tuple[Row, ...] = ()


def history_reads(catalogue: Any) -> dict | None:
    """The bounded reads behind current state, as ``(table, statement)`` by name.

    ``None`` while the catalogue has no ``_.LoadStatus``. A statement is
    ``None`` when its table does not exist yet.
    """

    if catalogue.columns_of(LOAD_STATUS) is None:
        return None
    evidence = _evidence_predicate(catalogue)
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
        EVIDENCE: (
            LOG,
            None
            if evidence is None
            else table_query(catalogue, LOG, predicate=evidence, order=_LOG_ORDER),
        ),
    }


def load_history_from(read) -> LoadHistory:
    return LoadHistory(statistics=read[STATISTICS], evidence=read[EVIDENCE])


def read_load_history(catalogue: Any) -> LoadHistory | None:
    """Return ``None`` while the catalogue has no ``_.LoadStatus``."""

    reads = history_reads(catalogue)
    if reads is None:
        return None
    return load_history_from(read_tables(catalogue, (), bounded=reads))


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


def _evidence_predicate(catalogue: Any) -> str | None:
    """``_.Log`` rows behind current state that a Health finding explains.

    Work that did not succeed, and work that succeeded on a failed load's last
    published state. A clean success explains nothing, so it is not read.
    """

    log = qualified_name(LOG)

    def column(name: str) -> str:
        return f"{log}.{identifier(LOG.public_name_of(name))}"

    behind = []
    for table, task in _LOGGED_AS:
        if catalogue.columns_of(table) is None:
            continue
        status = identifier(_STATUS)
        conditions = " AND ".join(
            f"{status}.{identifier(table.public_name_of(name))} = {column(name)}"
            for name in _LOG_MATCH
        )
        behind.append(
            f"({column('task_type')} = N'{task}' AND EXISTS (SELECT 1 FROM "
            f"{qualified_name(table)} AS {status} WHERE {conditions}))"
        )
    if not behind:
        return None
    result = LOG.column("result")
    clean = ", ".join(typed_literal(each, result) for each in (SUCCEEDED, SKIPPED))
    return (
        f"({' OR '.join(behind)}) AND ({column('result')} NOT IN ({clean}) "
        f"OR {column('details')} LIKE N'%{_STALE_INPUT}%')"
    )


__all__ = [
    "EVIDENCE",
    "LoadHistory",
    "STATISTICS",
    "history_reads",
    "load_history_from",
    "read_load_history",
]
