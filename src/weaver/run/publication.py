"""Wait for Warehouse data to become readable through Lakehouse shortcuts.

Require a new Delta commit and open every added Parquet file through each
consumer. A row count is insufficient because Delta may answer it from commit
statistics before the files are readable.

A load that changes its table's clustering swaps the table for a copy. Fabric
removes the table's OneLake folder at once and publishes the copy some tens of
seconds later as another Delta table, whose commits are numbered from zero
again. Its commits cannot be told from the replaced table's by name, so that
wait is for a Delta table other than the one the load began with.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from urllib.parse import unquote

from .result import RunError

PUBLICATION_TIMEOUT = 180.0
PUBLICATION_POLL_INTERVAL = 5.0
FIRST_COMMIT = "00000000000000000000.json"


@dataclass(frozen=True)
class Replaced:
    """A Warehouse table its load swapped for a copy."""

    #: What identified the Delta table OneLake held before the load, as
    #: :func:`published_table` reads it.
    table: str | None
    #: Whether the load then moved rows.
    wrote: bool


def published_table(store, log) -> str | None:
    """What identifies the Delta table OneLake holds at ``log``.

    Its table ID, from its first commit. ``None`` where OneLake holds no log,
    and an empty text where the first commit is no longer kept or cannot be
    read yet, which a newly published table never equals.
    """

    try:
        if not store.exists(log):
            return None
        first = log / FIRST_COMMIT
        if not store.exists(first):
            return ""
        data = store.read(first)
    except Exception:  # noqa: BLE001 - Fabric is replacing the folder
        return ""
    for line in data.decode("utf-8").splitlines():
        if '"metaData"' not in line:
            continue
        try:
            return str(json.loads(line)["metaData"]["id"])
        except (ValueError, KeyError, TypeError):
            return ""
    return ""


def published_commits(target_name, object_id, session, workspace) -> frozenset[str]:

    store = session.transport_store(workspace)
    log = _commit_log(target_name, object_id, session, workspace)
    if not store.exists(log):
        return frozenset()
    return frozenset(
        entry.name
        for entry in store.list(log)
        if not entry.is_directory and entry.name.endswith(".json")
    )


def await_publication(
    node,
    session,
    workspace,
    *,
    before: frozenset[str],
    readiness,
    timeout: float = PUBLICATION_TIMEOUT,
    poll: float = PUBLICATION_POLL_INTERVAL,
    where=None,
    replaced: Replaced | None = None,
) -> None:
    """Wait until every consumer path can open the files a new commit added.

    ``workspace`` holds the Warehouse. ``where`` gives the workspace holding
    each readiness path, which defaults to the same one; each consumer's files
    are opened from its own workspace.

    ``replaced`` says the load swapped the table for a copy. The wait is then
    for the copy, and ``before`` is not read.
    """

    object_id = node.publication_of.object_id
    store = session.transport_store(workspace)
    log = _commit_log(node.physical_target.name, object_id, session, workspace)
    places = [workspace if where is None else where(one) for one in readiness]
    roots = tuple(
        (place, _shortcut_root(one, session, place))
        for one, place in zip(readiness, places)
    )
    deadline = time.monotonic() + timeout
    commits: tuple[str, ...] = ()
    last_error: Exception | None = None
    while True:
        try:
            # Re-list on every attempt so concurrent commits join the same wait.
            commits = (
                _new_commits(store, log, before)
                if replaced is None
                else _republished(store, log, replaced)
            ) or commits
            if commits:
                added = _added_files(store, log, commits)
                for place, statements in _by_place(added, roots):
                    session.execute_spark_sql_batch(statements, workspace=place)
                return
        except Exception as exc:  # Fabric settles this surface asynchronously.
            last_error = exc
        if time.monotonic() >= deadline:
            raise _not_published(node, commits, last_error, timeout)
        time.sleep(poll)


def _by_place(paths, roots):
    """Probe statements grouped by the workspace that opens them, in order."""

    grouped: list = []
    for place, root in roots:
        statements = _probe_statements(paths, (root,))
        if not statements:
            continue
        for entry in grouped:
            if entry[0] is place:
                entry[1].extend(statements)
                break
        else:
            grouped.append((place, list(statements)))
    return grouped


#: Allowance for the Warehouse's clock running behind the one that stamped a
#: load's start.
CLOCK_SKEW_SECONDS = 5.0

#: Commit files read for their instants, newest first. An older commit is
#: taken as before the load.
COMMITS_READ = 50


def last_load(node, session, workspace):
    """When the table's last successful load started, if it wrote rows.

    Read from the catalogue that owns the table. ``None`` when no load has
    succeeded or the last one moved nothing, so there is nothing to wait for.
    """

    from ..catalogue.claims import catalogue_columns
    from ..catalogue.tables import LOAD_STATISTIC, LOAD_STATUS
    from ..targets import WarehouseTarget

    status, statistic = LOAD_STATUS.public_name_of, LOAD_STATISTIC.public_name_of
    keys = ("item_type", "item_name", "schema_name", "object_name")
    joined = " and ".join(f"t.[{statistic(k)}] = s.[{status(k)}]" for k in keys)
    where = " and ".join(f"s.[{status(k)}] = ?" for k in keys)
    moved = " + ".join(
        f"isnull(t.[{statistic(name)}], 0)"
        for name in ("rows_inserted", "rows_updated", "rows_deleted")
    )
    identity = node.publication_of
    schema, name = catalogue_columns(identity)
    rows = session.query_tsql(
        f"select top 1 s.[{status('result')}] as result, "
        f"s.[{status('started_datetime')}] as started, {moved} as moved "
        f"from [_].[{LOAD_STATUS.name}] as s "
        f"left join [_].[{LOAD_STATISTIC.name}] as t "
        f"on t.[{statistic('workflow_id')}] = s.[{status('workflow_id')}] and {joined} "
        f"where {where} "
        f"order by t.[{statistic('completed_datetime')}] desc",
        target=WarehouseTarget(warehouse=workspace.catalogue_item),
        workspace=workspace,
        parameters=[identity.item.item_type, identity.item.item_name, schema, name],
    )
    if not rows:
        return None
    row = rows[0]
    if str(row["result"]).casefold() not in ("succeeded", "rejected"):
        return None
    if not row["moved"]:
        return None
    return row["started"]


def commits_before(node, session, workspace, started) -> frozenset[str]:
    """The table's commits made before ``started``, by their own instants."""

    from datetime import timezone

    store = session.transport_store(workspace)
    log = _commit_log(
        node.physical_target.name, node.publication_of.object_id, session, workspace
    )
    if not store.exists(log):
        return frozenset()
    names = sorted(
        entry.name
        for entry in store.list(log)
        if not entry.is_directory and entry.name.endswith(".json")
    )
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    cutoff = (started.timestamp() - CLOCK_SKEW_SECONDS) * 1000
    recent = names[-COMMITS_READ:]
    before = set(names[: len(names) - len(recent)])
    for name in recent:
        if _committed_at(store.read(log / name)) < cutoff:
            before.add(name)
    return frozenset(before)


def _committed_at(data: bytes) -> float:
    """A commit's instant in milliseconds.

    Its commitInfo where it has one; a Fabric Warehouse writes none, so
    otherwise the newest file it added. A commit that adds no file, such as a
    table's first, holds nothing a reader waits for, so it counts as before.
    """

    added = []
    for line in data.decode("utf-8").splitlines():
        if not line.strip():
            continue
        action = json.loads(line)
        info = action.get("commitInfo")
        if info and info.get("timestamp") is not None:
            return float(info["timestamp"])
        stamp = (action.get("add") or {}).get("modificationTime")
        if stamp is not None:
            added.append(float(stamp))
    return max(added) if added else float("-inf")


def _commit_log(target_name, object_id, session, workspace):

    from ..fabric.resources import WAREHOUSE
    from ..targets import TABLES_AREA, ItemRef

    resolver = session.resolver(workspace)
    item = resolver.resolve(ItemRef(target_name), item_type=WAREHOUSE)
    root = resolver.external_root(item)
    return root.join(TABLES_AREA, object_id.schema, object_id.object, "_delta_log")


def _shortcut_root(readiness, session, workspace) -> str:

    from ..targets import ItemRef

    resolver = session.resolver(workspace)
    location = resolver.lakehouse_spark_location(ItemRef(readiness.target.name))
    return location.table_path(readiness.schema, readiness.object)


def _new_commits(store, log, before: frozenset[str]) -> tuple[str, ...]:

    if not store.exists(log):
        return ()
    return tuple(
        sorted(
            entry.name
            for entry in store.list(log)
            if not entry.is_directory
            and entry.name.endswith(".json")
            and entry.name not in before
        )
    )


def _republished(store, log, replaced: Replaced) -> tuple[str, ...]:
    """The commits of the Delta table OneLake holds in a replaced table's place.

    The copy is the new table's first commit. Rows the load then moved are in
    a later one, so a load that wrote waits for a second commit: OneLake can
    publish the copy before the load that follows it has finished.
    """

    table = published_table(store, log)
    if not table or table == replaced.table:
        return ()
    commits = _new_commits(store, log, frozenset())
    if replaced.wrote and len(commits) < 2:
        return ()
    return commits


def _added_files(store, log, commits) -> tuple[str, ...]:
    """Return live added files, decoding their log paths for Spark."""

    added: list[str] = []
    removed: set[str] = set()
    for name in commits:
        for line in store.read(log / name).splitlines():
            if not line.strip():
                continue
            action = json.loads(line)
            add = (action.get("add") or {}).get("path")
            if add:
                added.append(unquote(add))
            remove = (action.get("remove") or {}).get("path")
            if remove:
                removed.add(unquote(remove))
    return tuple(dict.fromkeys(path for path in added if path not in removed))


def _probe_statements(paths, roots) -> list[str]:

    return [
        f"select * from parquet.`{root}/{path}` limit 1"
        for root in roots
        for path in paths
    ]


def _not_published(node, commits, last_error, timeout: float) -> RunError:

    table = f"{node.physical_target.name}/{node.publication_of.object_id.qualified}"
    waited = int(timeout)
    if not commits:
        return RunError(
            f"No new OneLake Delta commit appeared for Warehouse table {table} "
            f"within {waited}s. Retry after publication completes."
        )
    detail = f": {type(last_error).__name__}: {last_error}" if last_error else ""
    return RunError(
        f"The new Parquet files for Warehouse table {table} were not readable "
        f"through its Lakehouse shortcuts within {waited}s{detail}. Retry after "
        "publication completes."
    )


class PublicationLedger:
    """Publication baselines and movement for loads followed by barriers.

    Capture each baseline before its load because the later barrier cannot
    reconstruct it. Loads without barriers do not read a Delta log.
    """

    def __init__(self, awaited: frozenset[str]) -> None:
        self._awaited = frozenset(awaited)
        self._before: dict[str, frozenset[str]] = {}
        self._table: dict[str, str | None] = {}
        self._moved: set[str] = set()
        self._replaced: set[str] = set()

    def awaits(self, node_id: str) -> bool:

        return node_id in self._awaited

    def observe(self, node, session, workspace) -> None:

        if not self.awaits(node.node_id):
            return
        self._before[node.node_id] = published_commits(
            node.physical_target.name, node.logical_id.object_id, session, workspace
        )
        # A load can swap its table to change the clustering, and only the
        # table held now tells the copy from it.
        self._table[node.node_id] = published_table(
            session.transport_store(workspace),
            _commit_log(
                node.physical_target.name,
                node.logical_id.object_id,
                session,
                workspace,
            ),
        )

    def settled(self, node_id: str, result) -> None:

        if result.rows_inserted or result.rows_updated or result.rows_deleted:
            self._moved.add(node_id)
        if result.repaired_clustering():
            self._replaced.add(node_id)

    def moved(self, node_id: str) -> bool:
        """Whether the load left anything in OneLake for a reader to wait on."""

        return node_id in self._moved or node_id in self._replaced

    def replaced(self, node_id: str) -> Replaced | None:
        """The swap the load made of its table, if it made one."""

        if node_id not in self._replaced:
            return None
        return Replaced(table=self._table.get(node_id), wrote=node_id in self._moved)

    def baseline(self, node_id: str) -> frozenset[str]:
        return self._before.get(node_id, frozenset())
