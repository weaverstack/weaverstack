"""Plan and execute a runtime graph."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Sequence

from .graph import RunGraph, graph_for
from .resolution import ENDPOINT_REFRESH, ONELAKE_PUBLICATION
from .result import (
    BLOCKED,
    FAILED,
    INVALID,
    PENDING,
    PRUNED,
    SKIPPED,
    SUCCEEDED,
    SUCCEEDED_WITH_REJECTS,
    VALIDATED,
    RunError,
    RunNodeResult,
    RunResult,
    findings,
    rows_moved,
    run_status,
)
from .state import RunState

#: Waits between loads that hold no data of their own.
_BARRIERS = (ENDPOINT_REFRESH, ONELAKE_PUBLICATION)

#: Outcomes that are a failure of this run, or left out because of one.
_FAULTS = (FAILED, INVALID, PRUNED)


def node_label(node) -> str:
    """Label a node with its action and canonical logical identity."""

    from .resolution import ENDPOINT_REFRESH, ONELAKE_PUBLICATION

    target = getattr(node, "physical_target", None)
    if getattr(node, "owner", None):
        target = f"{node.owner}: {target}"
    if node.primitive_kind == ENDPOINT_REFRESH:
        return f"Refresh {target} SQL endpoint"
    if node.primitive_kind == ONELAKE_PUBLICATION:
        consumers = ", ".join(
            sorted({str(one.target) for one in node.publication_targets})
        )
        waiting = f"{target} to {consumers}" if consumers else str(target)
        return f"Wait for OneLake publication: {waiting}"

    what = node.logical_id
    if what is None:
        return node.node_id
    if getattr(node, "owner", None):
        what = f"{node.owner}: {what}"
    # Validations use their Test or Assumption kind in the display label.
    verb = "Load" if node.role == LOAD else "Test"
    return f"{verb} {what}"


@contextmanager
def _node_substep(session, node, *, concurrent: bool = False):

    if session is None or not hasattr(session, "substep"):
        yield None
        return
    opened = session.concurrent_substep if concurrent else session.substep
    with opened(node_label(node)) as frame:
        yield frame


def _conclude(frame, node, outcome) -> None:
    """Mark a node's frame with its outcome before the frame closes."""

    from .resolution import ENDPOINT_REFRESH, ONELAKE_PUBLICATION

    if frame is None:
        return
    if outcome.status == FAILED:
        frame.failed = True
    if outcome.status == SKIPPED:
        frame.skipped = True
        frame.note = "skipped"
        return
    if getattr(node, "installed", None) is not None:
        frame.note = findings(outcome.result) if frame.failed else None
    elif not frame.failed and node.primitive_kind not in (
        ENDPOINT_REFRESH,
        ONELAKE_PUBLICATION,
    ):
        frame.note = rows_moved(outcome.result)


#: Run every loadable object installed in the requested logical items.
LOAD = "load"
#: Run the installed Tests and Assumptions in the requested logical items.
TEST = "test"


@dataclass(frozen=True)
class RunRequest:
    """A run selection and its execution policy.

    Item selection remains logical even when items share a physical target.
    """

    kind: str
    items: tuple
    #: Regular expressions selecting original installed loadables or validations.
    names: tuple[str, ...] = ()
    #: Original Load seeds, or the validations to run, by logical identity.
    #: ``None`` selects everything the requested items own.
    selected: tuple | None = None
    #: Continue through settled dependency failures, and report each outcome.
    fault_tolerant: bool = False
    #: Plan, resolve and report without dispatching anything.
    dry_run: bool = False
    #: Reconstruct each selected table from zero. ``load`` only, and local to
    #: what the request selected.
    reload: bool = False
    #: Waive the declared delete and update stability limits for this run only.
    #: ``load`` only. It waives nothing else: null and unique key checks, the
    #: reject threshold, fault tolerance, selection and bookmarks are untouched.
    ignore_stability_threshold: bool = False
    #: Recursively expand original Load seeds within the requested items.
    ancestors: bool = False
    descendants: bool = False
    concurrency: int | None = None

    def __post_init__(self) -> None:
        from ..concurrency import validate_concurrency
        from ..errors import CommandError

        validate_concurrency(self.concurrency)
        if not self.items:
            raise CommandError(f"{self.kind} needs at least one item")
        if (self.ancestors or self.descendants) and self.kind != LOAD:
            raise CommandError("ancestors and descendants apply only to loads")
        if self.reload and self.kind != LOAD:
            raise CommandError("reload applies only to loads")
        if self.ignore_stability_threshold and self.kind != LOAD:
            raise CommandError("ignore_stability_threshold applies only to loads")

    @classmethod
    def load(cls, items: Sequence, **policy) -> "RunRequest":
        policy["names"] = tuple(policy.get("names") or ())
        selected = policy.get("selected")
        policy["selected"] = None if selected is None else tuple(selected)
        return cls(kind=LOAD, items=tuple(items), **policy)

    @classmethod
    def test(cls, items: Sequence, **policy) -> "RunRequest":
        policy["names"] = tuple(policy.get("names") or ())
        selected = policy.get("selected")
        policy["selected"] = None if selected is None else tuple(selected)
        return cls(kind=TEST, items=tuple(items), **policy)

    @property
    def selection(self) -> tuple[str, ...] | None:
        return self.names or None

    @classmethod
    def from_mapping(cls, payload) -> "RunRequest":
        from ..declaration.model import WeaverDocumentId, WeaverItemId
        from ..joined_dag import parse_owned

        selected = payload.get("selected")
        return cls(
            kind=payload["kind"],
            items=tuple(
                parse_owned(one, WeaverItemId.parse) for one in payload["items"]
            ),
            names=tuple(payload.get("names") or ()),
            selected=None
            if selected is None
            else tuple(parse_owned(one, WeaverDocumentId.parse) for one in selected),
            fault_tolerant=bool(payload.get("fault_tolerant")),
            dry_run=bool(payload.get("dry_run")),
            reload=bool(payload.get("reload")),
            ignore_stability_threshold=bool(payload.get("ignore_stability_threshold")),
            ancestors=bool(payload.get("ancestors")),
            descendants=bool(payload.get("descendants")),
            concurrency=payload.get("concurrency"),
        )

    def to_mapping(self) -> dict:
        return {
            "kind": self.kind,
            "items": [str(item) for item in self.items],
            "names": list(self.names),
            "selected": None
            if self.selected is None
            else [str(one) for one in self.selected],
            "fault_tolerant": self.fault_tolerant,
            "dry_run": self.dry_run,
            "reload": self.reload,
            "ignore_stability_threshold": self.ignore_stability_threshold,
            "ancestors": self.ancestors,
            "descendants": self.descendants,
            "concurrency": self.concurrency,
        }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class Lanes:
    """How many nodes of each kind a run keeps going at once.

    A Python primitive, a load or a Lakehouse validation, that starts beside
    others runs in a Spark session of its own, in the host's one Spark
    application. A Warehouse procedure holds a connection of its own Warehouse.
    Anything else is a short wait.
    """

    spark: int = 4
    warehouse: int = 4
    other: int = 4

    @classmethod
    def configured(cls, workspace) -> "Lanes":
        """The lanes a Workspace's ``execution.run`` sets."""

        if workspace is None:
            return cls()
        run = workspace.execution.run
        return cls(spark=run.spark_concurrency, warehouse=run.warehouse_concurrency)

    def of(self, node, workspace: str | None = None) -> tuple:
        """The lane a node takes. ``workspace`` names the workspace of a node
        in a run across catalogues: a Warehouse name is unique only within one,
        and two catalogues there share its Warehouses."""

        from .resolution import SPARK_KINDS, WAREHOUSE_PROCEDURE

        if node.primitive_kind in SPARK_KINDS:
            return ("spark",)
        if node.primitive_kind == WAREHOUSE_PROCEDURE:
            name = getattr(node.physical_target, "name", "")
            if workspace is None:
                return ("warehouse", name)
            return ("warehouse", workspace.casefold(), name.casefold())
        return ("other",)

    def limit(self, lane: tuple) -> int:
        return {"spark": self.spark, "warehouse": self.warehouse}.get(
            lane[0], self.other
        )


def needs_spark(graph) -> bool:
    """Whether a run graph executes anything on Spark."""

    from .resolution import SPARK_KINDS

    return any(node.primitive_kind in SPARK_KINDS for node in graph.nodes)


def _blocked_by(node, upstream, *, validated: bool = False):

    from .result import DEPENDENCY_BLOCKED, error

    what = "did not validate" if validated else "did not succeed"
    return error(
        DEPENDENCY_BLOCKED,
        f"Cannot run {node.node_id}: " + ", ".join(sorted(upstream)) + f" {what}",
        source="run.runner",
    )


class Runner:
    """Execute a runtime graph and collect its results."""

    def __init__(
        self,
        state: RunState,
        request: RunRequest,
        *,
        workspace: object | None = None,
        can_refresh: bool = True,
        graph: RunGraph | None = None,
    ) -> None:
        self.state = state
        self.request = request
        self.workspace = workspace
        #: Whether this host has a SQL analytics endpoint.
        self.can_refresh = can_refresh
        self._graph: RunGraph | None = graph
        self._events: list[dict] = []
        #: One deployed-module scope per catalogue, opened when first needed.
        self._runtime_scopes: dict = {}
        self._publication = None
        #: Node id to the error naming an installation Fabric no longer matches.
        self._identity: dict = {}
        #: Node id to the failed loads it read, directly or through another
        #: load that read them, in this run.
        self._stale: dict[str, frozenset[str]] = {}
        #: Pruned node id to the failed nodes that left it out of the run.
        self._pruned: dict[str, frozenset[str]] = {}
        #: Run-level findings the run reports and records nowhere.
        self._notes: list = []

    @property
    def graph(self) -> RunGraph:

        if self._graph is None:
            self._graph = graph_for(self.request, self.state)
        return self._graph

    def plan(self) -> RunGraph:
        return self.graph

    @property
    def events(self) -> tuple[dict, ...]:

        return tuple(self._events)

    def resolve(self, node):

        from dataclasses import replace

        from .resolution import resolve

        resolved = resolve(node, can_refresh=self.can_refresh)
        refused = self._identity.get(node.node_id)
        if refused:
            return replace(resolved, messages=(*resolved.messages, *refused))
        return resolved

    def workspace_for(self, node):
        """The Workspace a node runs in: its catalogue's, or the run's."""

        return self.state.workspace_for(getattr(node, "owner", None), self.workspace)

    def runtime_scope(self, session=None, owner: str | None = None):
        """Open the deployed-module scope only when a node imports from it.

        Each catalogue's modules import against its own workspace and catalogue.
        """

        scope = self._runtime_scopes.get(owner)
        if scope is None:
            from .runtime_boundary import LazyRunScope, open_runtime_scope

            workspace = self.state.workspace_for(owner, self.workspace)
            catalogue = self.state.catalogue_for(owner)
            scope = self._runtime_scopes[owner] = LazyRunScope(
                lambda: open_runtime_scope(
                    session,
                    workspace=workspace,
                    # Read once for the run, handed to whatever imports a module.
                    catalogue=catalogue,
                )
            )
        return scope

    @property
    def publication(self):

        if self._publication is None:
            from .publication import PublicationLedger
            from .resolution import ONELAKE_PUBLICATION

            self._publication = PublicationLedger(
                frozenset(
                    node.produced_by
                    for node in self.graph.nodes
                    if node.primitive_kind == ONELAKE_PUBLICATION and node.produced_by
                )
            )
        return self._publication

    def _close_runtime(self) -> None:

        holders, self._runtime_scopes = self._runtime_scopes, {}
        for holder in holders.values():
            holder.close()

    def run(
        self,
        *,
        session: object | None = None,
        dispatch: Callable | None = None,
        on_node: Callable | None = None,
        before_node: Callable | None = None,
        lanes: Lanes | None = None,
    ) -> RunResult:
        """Execute the graph and return every planned node's result.

        ``before_node`` runs only before dispatch. ``on_node`` runs whenever a
        node settles, including skipped, unresolved and pending nodes, but
        never for a pruned one: what a failure left out of the run records
        nothing, so its catalogue state stays what its last load left.

        ``lanes`` runs independent nodes at once, within those limits. Without
        them nodes run one at a time in graph order. Either way a node settles,
        and ``on_node`` sees it, in this thread.
        """

        started = _now()
        graph = self.graph
        ordered = graph.order()

        if self.request.dry_run:
            return self._result(self._dry_run(ordered), started=started)

        # With no catalogue each installation was just resolved from Fabric.
        # A joined run's places each have one, whatever the working workspace.
        if session is not None and (
            self.state.places or getattr(self.workspace, "catalogue", None)
        ):
            from .identity import identity_messages

            owners = dict.fromkeys(getattr(node, "owner", None) for node in ordered)
            for owner in owners:
                self._identity.update(
                    identity_messages(
                        self.state.catalogue_for(owner),
                        [node for node in ordered if node.owner == owner],
                        session=session,
                        workspace=self.state.workspace_for(owner, self.workspace),
                    )
                )

        if dispatch is None:
            from .dispatch import dispatch_primitive

            dispatch = dispatch_primitive

        statuses: dict[str, str] = {node.node_id: PENDING for node in ordered}
        results: dict[str, RunNodeResult] = {}
        stopped = False
        # Always close imported modules before another run can reuse them.

        def settle(result: RunNodeResult, status: str | None = None) -> None:
            results[result.node_id] = result
            if status is not None:
                statuses[result.node_id] = status
            self._events.append({"node": result.node_id, "status": result.status})
            if on_node is not None and result.status != PRUNED:
                on_node(result)

        def _execute() -> None:
            nonlocal stopped

            for node in ordered:
                decided, resolved = self._decision(node, statuses, stopped=stopped)
                if decided is not None:
                    settle(decided, decided.status)
                    if decided.status == INVALID and self._stops(node):
                        stopped = True
                    continue

                settle(
                    self._read_inputs(
                        self._dispatched(
                            node,
                            dispatch=dispatch,
                            session=session,
                            resolved=resolved,
                            before=before_node,
                        ),
                        statuses,
                    ),
                    None,
                )
                status = results[node.node_id].status
                statuses[node.node_id] = status
                if status == FAILED and self._stops(node):
                    stopped = True

        try:
            if lanes is None:
                _execute()
            else:
                self._execute_concurrently(
                    ordered,
                    statuses=statuses,
                    settle=settle,
                    session=session,
                    dispatch=dispatch,
                    before=before_node,
                    lanes=lanes,
                )
        finally:
            self._close_runtime()

        nodes = tuple(results[node.node_id] for node in ordered)
        return self._result(nodes, started=started)

    def _execute_concurrently(
        self,
        ordered,
        *,
        statuses,
        settle,
        session,
        dispatch,
        before,
        lanes: Lanes,
    ) -> None:
        """Dispatch every node whose upstream has settled, within ``lanes``.

        Each node is decided as the serial run decides it, once its upstream has
        settled. Of the nodes ready at once, the one with the longest chain still
        beneath it starts first, so a barrier such as an endpoint refresh is
        reached early and the work behind it overlaps the rest; ties keep graph
        order. A failure that stops the run starts nothing more: what is
        running finishes and settles, and what had not started is left pending.
        """

        from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

        # Made here, once, rather than by whichever worker first asks.
        self.publication
        for owner in dict.fromkeys(node.owner for node in ordered):
            self.runtime_scope(session, owner)
        heights = self.graph.topology.heights()
        waiting = sorted(ordered, key=lambda node: -heights[node.node_id])
        decided: set[str] = set()
        running: dict = {}
        occupied: dict = {}
        stopped = False

        def record(result: RunNodeResult, status: str | None = None) -> None:
            nonlocal stopped
            if result.executed:
                result = self._read_inputs(result, statuses)
            settle(result, status)
            decided.add(result.node_id)
            statuses[result.node_id] = result.status
            if result.status in (FAILED, INVALID) and self._stops(
                self.graph.by_id[result.node_id]
            ):
                stopped = True

        def prepared(node) -> RunNodeResult | None:
            """Run ``before`` here, where the run's record is written."""

            if before is None:
                return None
            from .outcome import settle as outcome

            try:
                before(node)
            except Exception as exc:  # noqa: BLE001 - failures become node results
                raised = outcome(node, raised=exc)
                return self._settled(
                    node,
                    raised.status,
                    executed=True,
                    result=raised.result,
                    messages=raised.messages,
                    started_at=_now(),
                    raised=raised.raised,
                    refused=raised.refused,
                )
            return None

        def drain(pool) -> bool:
            """Settle or start what can move now, and say whether anything did.

            Every ready node is decided first, so a stop decided among them
            starts none of the others; then the ready nodes start in height
            order while the run has not stopped and their lanes have room.
            """

            moved = False
            ready = []
            for node in list(waiting):
                if not self.graph.upstream(node.node_id) <= decided:
                    continue
                settled, resolved = self._decision(node, statuses, stopped=stopped)
                if settled is None:
                    ready.append((node, resolved))
                    continue
                waiting.remove(node)
                record(settled)
                moved = True
            for node, resolved in ready:
                if stopped:
                    break
                if (
                    self.request.concurrency is not None
                    and len(running) >= self.request.concurrency
                ):
                    break
                lane = lanes.of(
                    node,
                    None if node.owner is None else self.workspace_for(node).workspace,
                )
                if occupied.get(lane, 0) >= lanes.limit(lane):
                    continue
                waiting.remove(node)
                moved = True
                failed = prepared(node)
                if failed is not None:
                    record(failed)
                    continue
                # Alone on the host's Spark, a node needs no session of its own.
                isolated = lane == ("spark",) and occupied.get(lane, 0) > 0
                occupied[lane] = occupied.get(lane, 0) + 1
                future = pool.submit(
                    self._dispatched,
                    node,
                    dispatch=dispatch,
                    session=session,
                    resolved=resolved,
                    concurrent=True,
                    isolated=isolated,
                )
                running[future] = lane
            return moved

        workers = lanes.spark + lanes.warehouse + lanes.other
        if self.request.concurrency is not None:
            workers = min(workers, self.request.concurrency)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            while waiting or running:
                while drain(pool):
                    pass
                if not running:
                    if waiting:
                        raise RunError(
                            "These nodes could not start within the run's lanes: "
                            + ", ".join(self._name(one.node_id) for one in waiting)
                        )
                    break
                done, _pending = wait(running, return_when=FIRST_COMPLETED)
                for future in done:
                    occupied[running.pop(future)] -= 1
                    record(future.result())

    def _decision(self, node, statuses, *, stopped: bool):
        """How a node settles without dispatch, or what it resolved to.

        Returns ``(result, None)`` for a node that settles here and
        ``(None, resolved)`` for one to dispatch. The serial and concurrent
        runs both decide through this, in one order: something upstream keeps
        it out, the run has stopped, it cannot be resolved, or the host cannot
        run it.
        """

        kept_out = self._kept_out(node, statuses)
        if kept_out is not None:
            return kept_out, None
        if stopped:
            # Fail-fast leaves otherwise-ready nodes pending.
            return self._settled(node, PENDING), None
        resolved = self.resolve(node)
        if not resolved.valid:
            # Invalid means resolution failed before dispatch.
            return (
                self._settled(
                    node,
                    INVALID,
                    messages=resolved.messages,
                    location=resolved.dispatch_location,
                ),
                None,
            )
        if resolved.unsupported:
            # Skip nodes unsupported by the current host.
            return (
                self._settled(
                    node,
                    SKIPPED,
                    messages=resolved.messages,
                    location=resolved.dispatch_location,
                ),
                None,
            )
        return None, resolved

    def _dry_run(self, ordered) -> tuple:

        resolutions = {node.node_id: self.resolve(node) for node in ordered}
        invalid = {node_id for node_id, one in resolutions.items() if not one.valid}
        blocked: dict[str, set[str]] = {}
        for node_id in invalid:
            for downstream in self.graph.descendants(node_id):
                blocked.setdefault(downstream, set()).add(node_id)

        settled = []
        for node in ordered:
            resolved = resolutions[node.node_id]
            causes = sorted(blocked.get(node.node_id, ()))
            if resolved.valid and causes:
                settled.append(
                    self._settled(
                        node,
                        BLOCKED,
                        messages=(_blocked_by(node, causes, validated=True),),
                        location=resolved.dispatch_location,
                    )
                )
            elif resolved.valid:
                # Unsupported nodes are valid but would be skipped.
                settled.append(
                    self._settled(
                        node,
                        VALIDATED,
                        messages=resolved.messages,
                        location=resolved.dispatch_location,
                    )
                )
            else:
                settled.append(
                    self._settled(
                        node,
                        INVALID,
                        messages=resolved.messages,
                        location=resolved.dispatch_location,
                    )
                )
        return tuple(settled)

    def _dispatched(
        self,
        node,
        *,
        dispatch,
        session,
        resolved=None,
        before=None,
        concurrent=False,
        isolated=False,
    ) -> RunNodeResult:
        """Dispatch one node, treating ``before`` failures as node failures."""

        from .outcome import settle

        started = _now()
        location = getattr(resolved, "dispatch_location", None)
        # Record one timing frame for each dispatched node.
        with _node_substep(session, node, concurrent=concurrent) as frame:
            try:
                if before is not None:
                    before(node)
                returned = dispatch(
                    node,
                    session=session,
                    state=self.state,
                    resolved=resolved,
                    fault_tolerant=self.request.fault_tolerant,
                    reload=self.request.reload,
                    ignore_stability_threshold=(
                        self.request.ignore_stability_threshold
                    ),
                    open_runtime=self.runtime_scope(session, node.owner),
                    workspace=self.workspace_for(node),
                    publication=self.publication,
                    isolated=isolated,
                )
            except Exception as exc:  # noqa: BLE001 - failures become node results
                # Do not intercept process-control exceptions.
                outcome = settle(node, raised=exc)
            else:
                outcome = settle(node, returned=returned)
            _conclude(frame, node, outcome)
        return self._settled(
            node,
            outcome.status,
            executed=True,
            location=location,
            result=outcome.result,
            messages=outcome.messages,
            started_at=started,
            raised=outcome.raised,
            refused=outcome.refused,
        )

    #: Upstream outcomes that permit downstream work.
    _SATISFIED = (SUCCEEDED, SUCCEEDED_WITH_REJECTS, SKIPPED, VALIDATED)

    def fault_tolerance_of(self, node) -> str:
        """What a failure of ``node`` does to the rest of this run.

        A run without fault tolerance stops on any failure, whatever is
        declared. In a fault-tolerant run the object's ``Fault tolerance``
        decides, and an object that declares none continues.
        """

        from ..declaration.metadata import (
            FAULT_TOLERANCE_CONTINUE,
            FAULT_TOLERANCE_STOP,
        )

        if not self.request.fault_tolerant:
            return FAULT_TOLERANCE_STOP
        return getattr(node, "fault_tolerance", None) or FAULT_TOLERANCE_CONTINUE

    def _stops(self, node) -> bool:
        from ..declaration.metadata import FAULT_TOLERANCE_STOP

        return self.fault_tolerance_of(node) == FAULT_TOLERANCE_STOP

    def _continues(self, node) -> bool:
        from ..declaration.metadata import FAULT_TOLERANCE_CONTINUE

        return self.fault_tolerance_of(node) == FAULT_TOLERANCE_CONTINUE

    def _producers(self, node_id: str) -> tuple[str, ...]:
        """The loads this node reads: its direct upstream loads, and those it
        reads across a barrier. A pair whose path closes a cycle is left out,
        as the dispatch graph leaves it out."""

        found = self.graph.by_id
        direct = (
            upstream
            for upstream in self.graph.upstream(node_id)
            if found[upstream].primitive_kind not in _BARRIERS
        )
        ancestors = None
        across = []
        for producer, consumer in self.graph.barrier_reads:
            if consumer != node_id:
                continue
            if ancestors is None:
                ancestors = frozenset(self.graph.topology.ancestors(node_id))
            if producer in ancestors:
                across.append(producer)
        return tuple(dict.fromkeys((*direct, *across)))

    def _read_past(self, producer: str, statuses) -> bool:
        """Whether a reader runs past this load's failure on what it last
        published. Only a failed load that continues; never one left out of
        the run or one that could not be resolved."""

        return statuses.get(producer) == FAILED and self._continues(
            self.graph.by_id[producer]
        )

    def _blocking(self, node, statuses) -> tuple[str, ...]:
        """The upstream nodes that keep this one from running.

        A failed load is read past only when its fault tolerance is
        ``continue``, never a failed endpoint refresh or publication wait: the
        reader would read data that is not there yet. A barrier waits on every
        load behind it and holds none of their data, so it runs past any
        failed or pruned load, and the reader behind it is judged by the loads
        it reads across it.
        """

        found = self.graph.by_id
        barrier = node.primitive_kind in _BARRIERS

        def satisfied(upstream) -> bool:
            status = statuses.get(upstream)
            if status in self._SATISFIED:
                return True
            if found[upstream].primitive_kind in _BARRIERS:
                return False
            if barrier:
                return status in _FAULTS
            return self._read_past(upstream, statuses)

        blocking = {
            upstream
            for upstream in self.graph.upstream(node.node_id)
            if not satisfied(upstream)
        }
        if not barrier:
            blocking.update(
                producer
                for producer in self._producers(node.node_id)
                if statuses.get(producer) in _FAULTS
                and not self._read_past(producer, statuses)
            )
        return tuple(sorted(blocking))

    def _kept_out(self, node, statuses) -> RunNodeResult | None:
        """The outcome of a node something upstream keeps from running.

        Beneath a failure it is pruned: it never starts, and the run records
        nothing for it. Its report names the failed nodes that caused it, and
        what is beneath it is pruned for the same cause. Otherwise what keeps
        it out is a stopped run, and it stays pending as the rest of that run
        does.
        """

        blocking = self._blocking(node, statuses)
        if not blocking:
            return None
        faults = [one for one in blocking if statuses.get(one) in _FAULTS]
        if not faults:
            return self._settled(node, PENDING)
        if node.installed is not None:
            # A validation checks the data as it stands, which is what its
            # failed or pruned loads last published, so a failure never keeps
            # one out. Only a stopped run does.
            return None
        causes = frozenset(
            cause for one in faults for cause in self._pruned.get(one, frozenset({one}))
        )
        self._pruned[node.node_id] = causes
        return self._pruned_by(
            node,
            [f"{name} failed" for name in sorted(self._name(one) for one in causes)],
            detail=", ".join(sorted(causes)),
        )

    def _pruned_by(self, node, reasons, *, detail: str) -> RunNodeResult:
        from .result import DEPENDENCY_PRUNED, warning

        return self._settled(
            node,
            PRUNED,
            messages=(
                warning(
                    DEPENDENCY_PRUNED,
                    "Not run, and nothing recorded: " + "; ".join(reasons),
                    detail=detail,
                    source="run.runner",
                ),
            ),
        )

    def _name(self, node_id: str) -> str:
        """A node as a report names it, with its catalogue's label in a run
        across catalogues."""

        found = self.graph.by_id[node_id]
        name = str(found.logical_id) if found.logical_id else node_label(found)
        owner = getattr(found, "owner", None)
        return f"{owner}: {name}" if owner else name

    def _read_inputs(self, result: RunNodeResult, statuses) -> RunNodeResult:
        """Note when an executed node read a load that failed in this run.

        It ran on that load's last published state, directly or through
        another load that did. A barrier holds no data, so it reads nothing
        stale and passes nothing on. The note is the run report's only: Health
        reads the same condition from ancestry and names it
        ``load_ancestor_unestablished``.
        """

        # Only a node that published read anything: a skipped Static load or
        # one whose preparation failed did not.
        if result.primitive_kind in _BARRIERS or result.status not in (
            SUCCEEDED,
            SUCCEEDED_WITH_REJECTS,
        ):
            return result

        from ..catalogue.tables import FAILED as FAILED_RESULT
        from ..health import LOAD_ANCESTOR_UNESTABLISHED, describe_unestablished
        from .result import warning

        failed: set[str] = set()
        for producer in self._producers(result.node_id):
            if statuses.get(producer) == FAILED:
                failed.add(producer)
            else:
                failed.update(self._stale.get(producer, ()))
        if not failed:
            return result
        self._stale[result.node_id] = frozenset(failed)
        names = sorted(self._name(one) for one in failed)
        self._notes.append(
            warning(
                LOAD_ANCESTOR_UNESTABLISHED,
                f"{self._name(result.node_id)} ran on what was last "
                "published: "
                + "; ".join(
                    describe_unestablished(name, FAILED_RESULT) for name in names
                ),
                source="run.runner",
            )
        )
        return result

    def _settled(
        self,
        node,
        status: str,
        *,
        executed: bool = False,
        messages: tuple = (),
        result: object = None,
        started_at: str | None = None,
        location: str | None = None,
        raised: bool = False,
        refused: bool = False,
    ) -> RunNodeResult:
        target_type = getattr(node.physical_target, "kind", None)
        if target_type:
            target_type = str(node.physical_target).partition("/")[0]
        target_name = getattr(node.physical_target, "name", None)
        from ..catalogue.claims import catalogue_columns

        # Keyed as every catalogue table keys it, area and all, because these
        # two columns are what the ``_.Log`` row is written from.
        stored = (
            catalogue_columns(node.logical_id)
            if getattr(node.logical_id, "object_id", None) is not None
            else (None, None)
        )
        return RunNodeResult(
            node_id=node.node_id,
            physical_target=str(node.physical_target),
            primitive_kind=node.primitive_kind,
            dispatch_location=location,
            role=node.role,
            raised=raised,
            logical_id=str(node.logical_id) if node.logical_id else None,
            status=status,
            refused=refused,
            executed=executed,
            messages=messages,
            result=result,
            started_at=started_at,
            finished_at=_now() if executed else None,
            target_type=target_type,
            target_name=target_name,
            schema_name=stored[0],
            object_name=stored[1],
            catalogue=getattr(node, "owner", None),
        )

    def _result(self, nodes, *, started: str) -> RunResult:
        graph = self.graph
        return RunResult(
            kind=self.request.kind,
            requested=tuple(str(item) for item in self.request.items),
            status=run_status(nodes, dry_run=self.request.dry_run),
            dry_run=self.request.dry_run,
            fault_tolerant=self.request.fault_tolerant,
            reload=self.request.reload,
            ignore_stability_threshold=self.request.ignore_stability_threshold,
            nodes=nodes,
            edges=graph.edges,
            order=tuple(node.node_id for node in graph.order()),
            messages=(*graph.messages, *self._notes),
            selection=self.request.selection,
            started_at=started,
            finished_at=_now(),
            workspace=(
                None
                if self.workspace is None
                else str(getattr(self.workspace, "workspace", self.workspace))
            ),
            catalogues=tuple(place.reference for place in self.state.places),
        )


__all__ = ["Lanes", "Runner"]
