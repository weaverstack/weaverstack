"""Cluster a Warehouse table in place, and wait for OneLake to hold it again.

A Warehouse has no statement that alters clustering, so the table is copied
into one clustered as declared and swapped into its place. The swap replaces
the table's OneLake folder: Fabric removes the old Delta table at once and
publishes the new one some tens of seconds later, with a new table ID. Nothing
else in a Build waits for that, so this action does. It ends once the first
commit of a Delta table other than the one it replaced is in OneLake, and a
Load or a shortcut that reads the table straight after the Build finds it.
A table made too recently for OneLake to hold it yet is waited for the same
way.

The comparison is one TDS read, and a table already clustered as declared
ends there.
"""

from __future__ import annotations

import json
import time
from typing import Any

from ...errors import InstallError
from .base import InstallationContext, Waiting

EXECUTOR = "cluster_warehouse_table"
TIMEOUT = 180.0
POLL_INTERVAL = 2.0
FIRST_COMMIT = "00000000000000000000.json"


class ClusterWarehouseTableExecutor:
    """Waiting state is plain data, because the invocation ledger records it."""

    name = EXECUTOR
    resumable = True
    #: Outlasts the wait, so its own failure says what OneLake never published.
    timeout = TIMEOUT + 60.0

    def execute(
        self, action, payload, context: InstallationContext, state=None
    ) -> dict[str, Any] | Waiting:
        if payload is None:
            raise InstallError(f"{action.id!r} names no table to cluster")
        if context.sql is None:
            raise InstallError(
                f"{action.id!r} needs a SQL executor but none was provided. A "
                "Warehouse install must supply one"
            )
        instruction = json.loads(payload.decode("utf-8"))
        log = _delta_log(context, instruction)
        if state is None:
            rows = context.sql.query(instruction["differs"])
            if not (rows and rows[0]["differs"]):
                return {
                    "cluster_by": instruction["cluster_by"],
                    "clustering_changed": False,
                }
            replaced = _published(context.store, log)
            started = time.monotonic()
            context.sql.execute_script(instruction["swap"])
            state = {
                "replaced": replaced,
                "started": started,
                "swapped_after_seconds": round(time.monotonic() - started, 1),
            }
        details = {
            "cluster_by": instruction["cluster_by"],
            "clustering_changed": True,
            "swapped_after_seconds": state["swapped_after_seconds"],
        }
        if log is None:
            return details
        elapsed = time.monotonic() - state["started"]
        published = _published(context.store, log)
        if published and published != state["replaced"]:
            return {**details, "published_after_seconds": round(elapsed, 1)}
        if elapsed >= TIMEOUT:
            raise InstallError(
                f"{instruction['schema']}.{instruction['table']} is clustered as "
                f"declared, but OneLake did not publish it within {int(TIMEOUT)}s, "
                "so a Lakehouse reading it through a shortcut cannot yet. Build "
                "again once Fabric has published it"
            )
        return Waiting(state, POLL_INTERVAL)


def _delta_log(context, instruction):
    """The table's Delta log in OneLake, or ``None`` where it has no address."""

    from ...fabric.resources import WAREHOUSE
    from ...targets import TABLES_AREA, ItemRef

    resolve = getattr(context.resolver, "resolve", None)
    root = getattr(context.resolver, "external_root", None)
    if resolve is None or root is None or context.store is None:
        return None
    item = resolve(ItemRef(context.target.bound.name), item_type=WAREHOUSE)
    return root(item).join(
        TABLES_AREA, instruction["schema"], instruction["table"], "_delta_log"
    )


def _published(store, log) -> str | None:
    """What identifies the Delta table OneLake holds at ``log``.

    Its table ID, from its first commit. ``None`` where OneLake holds no log,
    and an empty text where the first commit is no longer kept or cannot be
    read yet, which a newly published table never equals.
    """

    from ...store import StoreError

    if log is None:
        return None
    try:
        if not store.exists(log):
            return None
        first = log / FIRST_COMMIT
        if not store.exists(first):
            return ""
        data = store.read(first)
    except StoreError:
        # Fabric is replacing the folder.
        return ""
    for line in data.decode("utf-8").splitlines():
        if '"metaData"' not in line:
            continue
        try:
            return str(json.loads(line)["metaData"]["id"])
        except (ValueError, KeyError, TypeError):
            return ""
    return ""
