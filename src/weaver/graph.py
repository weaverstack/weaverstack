"""Deterministic directed-graph operations."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from heapq import heapify, heappop, heappush
from itertools import count
from typing import Any, Iterable, Mapping

from .errors import GraphError


@dataclass(frozen=True)
class Edge:
    """``upstream`` must happen before ``downstream``."""

    upstream: str
    downstream: str

    def __str__(self) -> str:
        return f"{self.upstream} -> {self.downstream}"


@dataclass(eq=False, slots=True)
class _Ready:
    rank: Any
    sequence: int
    value: Any

    def __lt__(self, other):
        return self.rank < other.rank or (
            not other.rank < self.rank and self.sequence < other.sequence
        )


class Graph:
    """A directed graph over named nodes, ordered upstream first.

    A cycle is tolerated. Its members are ordered as if the edges closing it
    were absent: those are :attr:`cycle_edges`, and a consumer at the end of one
    reads what its producer last left. A caller whose order is physical, where
    an action cannot wait on itself, calls :meth:`require_acyclic`.
    """

    def __init__(
        self, nodes: Iterable[str], edges: Iterable[tuple[str, str]] = ()
    ) -> None:
        self._nodes = tuple(sorted(set(nodes)))
        # Impact expansion tests membership once per changed root.
        self._known = frozenset(self._nodes)
        known = self._known

        seen: set[tuple[str, str]] = set()
        collected: list[Edge] = []
        for upstream, downstream in edges:
            if upstream not in known:
                raise GraphError(f"edge from unknown node {upstream!r}")
            if downstream not in known:
                raise GraphError(f"edge to unknown node {downstream!r}")
            if upstream == downstream:
                raise GraphError(f"{upstream} depends on itself")
            if (upstream, downstream) in seen:
                continue
            seen.add((upstream, downstream))
            collected.append(Edge(upstream=upstream, downstream=downstream))
        self._edges = tuple(
            sorted(collected, key=lambda edge: (edge.upstream, edge.downstream))
        )

        self._downstream: Mapping[str, list[str]] = defaultdict(list)
        self._upstream: Mapping[str, list[str]] = defaultdict(list)
        for edge in self._edges:
            self._downstream[edge.upstream].append(edge.downstream)
            self._upstream[edge.downstream].append(edge.upstream)

        self._component = self._strong_components()
        self._cycles = tuple(
            sorted(
                {members for members in self._component.values() if len(members) > 1}
            )
        )
        self._order = self._topological_order()
        self._cycle_edges = self._against(self._order)
        closing = set(self._cycle_edges)
        self._forward_downstream: Mapping[str, list[str]] = defaultdict(list)
        self._forward_upstream: Mapping[str, list[str]] = defaultdict(list)
        for edge in self._edges:
            if edge not in closing:
                self._forward_downstream[edge.upstream].append(edge.downstream)
                self._forward_upstream[edge.downstream].append(edge.upstream)

    @property
    def nodes(self) -> tuple[str, ...]:
        return self._nodes

    @property
    def edges(self) -> tuple[Edge, ...]:
        return self._edges

    @property
    def cycles(self) -> tuple[tuple[str, ...], ...]:
        """Each set of nodes that reach one another, members sorted."""

        return self._cycles

    @property
    def cycle_edges(self) -> tuple[Edge, ...]:
        """The edges that close a cycle in :meth:`order`, in edge order."""

        return self._cycle_edges

    def component(self, node: str) -> tuple[str, ...]:
        """The nodes in a cycle with ``node``, itself included."""

        self._require(node)
        return self._component[node]

    def acyclic(self, key=None) -> "Graph":
        """This graph without the edges that close a cycle in ``order(key)``."""

        if not self._cycles:
            return self
        position = {node: index for index, node in enumerate(self.order(key))}
        return Graph(
            self._nodes,
            [
                (edge.upstream, edge.downstream)
                for edge in self._edges
                if position[edge.upstream] < position[edge.downstream]
            ],
        )

    def require_acyclic(self) -> None:
        """Refuse a cycle, naming one."""

        if not self._cycles:
            return
        placed = set(self._plain_order())
        cycle = self._find_cycle(set(self._nodes) - placed)
        raise GraphError("dependency cycle: " + " -> ".join(cycle))

    def __len__(self) -> int:
        return len(self._nodes)

    def __contains__(self, node: str) -> bool:
        return node in self._known

    def _require(self, node: str) -> None:
        if node not in self._known:
            raise GraphError(f"unknown node: {node!r}")

    def upstream_of(self, node: str) -> tuple[str, ...]:
        self._require(node)
        return tuple(sorted(self._upstream[node]))

    def downstream_of(self, node: str) -> tuple[str, ...]:
        self._require(node)
        return tuple(sorted(self._downstream[node]))

    def roots(self) -> tuple[str, ...]:
        return tuple(node for node in self._nodes if not self._upstream[node])

    def leaves(self) -> tuple[str, ...]:
        return tuple(node for node in self._nodes if not self._downstream[node])

    # --- ordering ---------------------------------------------------------

    def order(self, key=None) -> tuple[str, ...]:
        """Every node, upstream before downstream, ties broken by name.

        ``key`` maps a node to what breaks a tie, for a caller whose nodes
        carry an order of their own. A load dispatches by physical target before
        logical name, so its plan reads target by target.
        """

        return self._order if key is None else self._topological_order(key)

    def heights(self) -> dict[str, int]:
        """How many nodes the longest chain from each node to a leaf holds."""

        height: dict[str, int] = {}
        for node in reversed(self._order):
            below = self._forward_downstream[node]
            height[node] = 1 + max((height[child] for child in below), default=0)
        return height

    def layers(self) -> tuple[tuple[str, ...], ...]:
        """Waves that may run in parallel.

        Everything in a layer depends only on earlier layers, so a layer can be
        dispatched together and joined before the next begins.
        """

        depth: dict[str, int] = {}
        for node in self._order:
            parents = self._forward_upstream[node]
            depth[node] = max((depth[parent] + 1 for parent in parents), default=0)

        grouped: dict[int, list[str]] = defaultdict(list)
        for node, level in depth.items():
            grouped[level].append(node)
        return tuple(tuple(sorted(grouped[level])) for level in sorted(grouped))

    def _topological_order(self, key=None) -> tuple[str, ...]:
        """Take ready nodes in a settled order for reproducible plans and logs.

        Without a cycle this is the plain order. With one, each cycle is taken
        as a unit when everything upstream of it is placed, ranked by its first
        member.
        """

        if not self._cycles:
            return self._plain_order(key)
        rank = (lambda node: node) if key is None else key
        component = self._component

        def first(members):
            return min(rank(member) for member in members)

        waiting = {members: 0 for members in set(component.values())}
        below: dict[tuple[str, ...], set[tuple[str, ...]]] = defaultdict(set)
        for edge in self._edges:
            source, target = component[edge.upstream], component[edge.downstream]
            if source != target and target not in below[source]:
                below[source].add(target)
                waiting[target] += 1
        sequence = count()
        ready = [
            _Ready(first(m), next(sequence), m)
            for m, remaining in waiting.items()
            if remaining == 0
        ]
        heapify(ready)
        ordered: list[str] = []
        while ready:
            members = heappop(ready).value
            ordered.extend(self._order_within(members, rank))
            for target in below[members]:
                waiting[target] -= 1
                if waiting[target] == 0:
                    heappush(ready, _Ready(first(target), next(sequence), target))
        return tuple(ordered)

    def _plain_order(self, key=None) -> tuple[str, ...]:
        """Kahn's order, leaving out whatever a cycle prevents placing."""

        rank = (lambda node: node) if key is None else key
        remaining = {node: len(self._upstream[node]) for node in self._nodes}
        sequence = count()
        ready = [
            _Ready(rank(node), next(sequence), node)
            for node, waiting in remaining.items()
            if waiting == 0
        ]
        heapify(ready)
        ordered: list[str] = []

        while ready:
            node = heappop(ready).value
            ordered.append(node)
            for child in sorted(self._downstream[node]):
                remaining[child] -= 1
                if remaining[child] == 0:
                    heappush(ready, _Ready(rank(child), next(sequence), child))
        return tuple(ordered)

    def _order_within(self, members: tuple[str, ...], rank) -> list[str]:
        """One cycle's members: ready ones first, else the first by ``rank``.

        Taking the first unplaced member when none is ready is what cuts the
        cycle; the edges into it from members still waiting close it.
        """

        inside = set(members)
        waiting = {
            node: sum(1 for parent in self._upstream[node] if parent in inside)
            for node in members
        }
        placed: list[str] = []
        done: set[str] = set()
        ready: list[str] = []
        while len(placed) < len(members):
            if not ready:
                ready = [min((n for n in members if n not in done), key=rank)]
            node = ready.pop(0)
            if node in done:
                continue
            placed.append(node)
            done.add(node)
            for child in sorted(self._downstream[node]):
                if child in inside and child not in done:
                    waiting[child] -= 1
                    if waiting[child] <= 0 and child not in ready:
                        ready.append(child)
            ready.sort(key=rank)
        return placed

    def _against(self, order: tuple[str, ...]) -> tuple[Edge, ...]:
        position = {node: index for index, node in enumerate(order)}
        return tuple(
            edge
            for edge in self._edges
            if position[edge.upstream] > position[edge.downstream]
        )

    def _strong_components(self) -> dict[str, tuple[str, ...]]:
        """Each node's strongly connected component, by Tarjan's algorithm.

        Iterative, because a component can be deeper than the interpreter's
        stack.
        """

        index: dict[str, int] = {}
        low: dict[str, int] = {}
        on_stack: set[str] = set()
        stack: list[str] = []
        found: dict[str, tuple[str, ...]] = {}
        counter = 0
        for start in self._nodes:
            if start in index:
                continue
            work = [(start, iter(sorted(self._downstream[start])))]
            index[start] = low[start] = counter
            counter += 1
            stack.append(start)
            on_stack.add(start)
            while work:
                node, children = work[-1]
                advanced = False
                for child in children:
                    if child not in index:
                        index[child] = low[child] = counter
                        counter += 1
                        stack.append(child)
                        on_stack.add(child)
                        work.append((child, iter(sorted(self._downstream[child]))))
                        advanced = True
                        break
                    if child in on_stack:
                        low[node] = min(low[node], index[child])
                if advanced:
                    continue
                work.pop()
                if work:
                    parent = work[-1][0]
                    low[parent] = min(low[parent], low[node])
                if low[node] == index[node]:
                    members = []
                    while True:
                        member = stack.pop()
                        on_stack.discard(member)
                        members.append(member)
                        if member == node:
                            break
                    component = tuple(sorted(members))
                    for member in component:
                        found[member] = component
        return found

    def _find_cycle(self, candidates: set[str]) -> list[str]:
        """One cycle among the nodes ordering could not place.

        The walk carries its own stack. A residual component is as deep as the
        project that declared it, and a diagnostic that ran out of interpreter
        stack would replace the cycle a user has to fix with a crash inside the
        code that was going to name it.

        Roots and children are taken in sorted order, so the same repository
        always reports the same cycle.
        """

        seen: set[str] = set()
        for start in sorted(candidates):
            if start in seen:
                continue
            # The active path, and where each node on it sits, so a back edge is
            # sliced rather than searched for.
            path: list[str] = []
            depth: dict[str, int] = {}
            # Each frame is a node and the children it has left to try, reversed
            # so taking the next one is a pop from the end.
            stack: list[tuple[str, list[str]]] = []
            self._descend(start, candidates, path, depth, stack, seen)
            while stack:
                node, remaining = stack[-1]
                if not remaining:
                    stack.pop()
                    del depth[path.pop()]
                    continue
                child = remaining.pop()
                if child in depth:
                    return path[depth[child] :] + [child]
                if child in seen:
                    continue
                self._descend(child, candidates, path, depth, stack, seen)
        return sorted(candidates)

    def _descend(self, node, candidates, path, depth, stack, seen) -> None:
        """Put ``node`` on the active path with the children it may still try."""

        seen.add(node)
        depth[node] = len(path)
        path.append(node)
        stack.append(
            (
                node,
                sorted(
                    (child for child in self._downstream[node] if child in candidates),
                    reverse=True,
                ),
            )
        )

    # --- traversal --------------------------------------------------------

    def descendants(self, node: str, *, stop=None) -> tuple[str, ...]:
        """Everything reachable downstream, in dependency order.

        ``stop(name)`` true makes a node reachable but not passed through: what
        lies beyond it is reached only along another path.
        """

        return self._reach(node, self._downstream, stop=stop)

    def ancestors(self, node: str) -> tuple[str, ...]:
        """Everything reachable upstream, in dependency order."""

        return self._reach(node, self._upstream)

    def _reach(
        self, node: str, adjacency: Mapping[str, list[str]], *, stop=None
    ) -> tuple[str, ...]:
        self._require(node)
        found: set[str] = set()
        pending = list(adjacency[node])
        while pending:
            current = pending.pop()
            if current in found:
                continue
            found.add(current)
            if stop is None or not stop(current):
                pending.extend(adjacency[current])
        found.discard(node)
        return tuple(candidate for candidate in self._order if candidate in found)

    def subgraph(
        self,
        selection: Iterable[str],
        *,
        with_ancestors: bool = False,
        with_descendants: bool = False,
    ) -> "Graph":
        """A graph over a selection, optionally expanded along dependencies."""

        chosen: set[str] = set()
        for node in selection:
            self._require(node)
            chosen.add(node)
            if with_ancestors:
                chosen.update(self.ancestors(node))
            if with_descendants:
                chosen.update(self.descendants(node))
        return Graph(
            chosen,
            [
                (edge.upstream, edge.downstream)
                for edge in self._edges
                if edge.upstream in chosen and edge.downstream in chosen
            ],
        )
