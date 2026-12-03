"""A load's dry run in the shared plan frame.

:func:`load_frame` turns a dry-run :class:`~weaver.load_report.LoadRunReport`
into the structure :func:`weaver.dry_run.render_plan` accepts. Each item says
what it loads and what each load waits for; under ``--reload`` each table is
listed once, as emptied and reloaded from the start. Endpoint refreshes and
OneLake publications are waits between loads, not work a person asked for, so
they appear only in the order they impose and in a short note.

A load graph may hold a cycle. Its closing edges run against dispatch order, so
"after" follows only the edges that run forwards, and a note names the loads
that read one another.
"""

from __future__ import annotations

from typing import Mapping

from .dry_run import DROPPED_DATA, LOADED, REFRESHED
from .graph import Graph
from .installed import PYTHON_FOLDER, SEMANTIC_REFRESH
from .load_plan import ENDPOINT_REFRESH, ONELAKE_PUBLICATION
from .load_report import INVALID

#: Primitive kinds that wait between loads rather than load anything.
_BARRIERS = (ENDPOINT_REFRESH, ONELAKE_PUBLICATION)

#: Upstream names listed in "after ...", then "and N more".
_AFTER_LIMIT = 3


def load_frame(report) -> dict:
    """The plan structure for a dry-run load report."""

    nodes = _in_order(report)
    by_id = {node.node_id: node for node in nodes}
    position = {node.node_id: index for index, node in enumerate(nodes)}
    upstream: dict[str, list[str]] = {}
    downstream: dict[str, list[str]] = {}
    for before, after in report.edges:
        # A cycle's closing edge reads what the last load left; nothing waits on it.
        if (
            before in position
            and after in position
            and position[before] < position[after]
        ):
            upstream.setdefault(after, []).append(before)
            downstream.setdefault(before, []).append(after)

    def loads_before(node_id: str, seen: set[str] | None = None) -> list[str]:
        """The loads ``node_id`` waits for, looking through the waits between."""

        seen = {node_id} if seen is None else seen
        found: list[str] = []
        for each in upstream.get(node_id, ()):
            if each in seen or each not in by_id:
                continue
            seen.add(each)
            if by_id[each].primitive_kind in _BARRIERS:
                found.extend(loads_before(each, seen))
            else:
                found.append(each)
        return sorted(set(found), key=lambda each: position[each])

    def loads_after(node_id: str, seen: set[str] | None = None) -> list[str]:
        seen = {node_id} if seen is None else seen
        found: list[str] = []
        for each in downstream.get(node_id, ()):
            if each in seen or each not in by_id:
                continue
            seen.add(each)
            if by_id[each].primitive_kind in _BARRIERS:
                found.extend(loads_after(each, seen))
            else:
                found.append(each)
        return sorted(set(found), key=lambda each: position[each])

    items: dict[tuple, dict] = {}
    totals: dict[str, int] = {}
    reloaded = False
    warnings: list[str] = []
    for node in nodes:
        if node.primitive_kind in _BARRIERS:
            continue
        item, name = _logical(node)
        for message in node.messages:
            if message.severity != "info":
                label = name or _labelled(node.catalogue, item)
                warnings.append(f"{label}: {message.message}")
        if node.status == INVALID:
            continue  # It cannot run; its warning says why.
        key = (node.catalogue, item, _physical_name(node.physical_target))
        entry = items.setdefault(
            key,
            {
                "item": _labelled(node.catalogue, item),
                "target": key[2],
                "groups": [],
                "_groups": {},
            },
        )
        after = _after(
            [by_id[each] for each in loads_before(node.node_id)],
            catalogue=node.catalogue,
            item=item,
        )
        if node.primitive_kind == SEMANTIC_REFRESH:
            detail = "Power BI reloads its data"
            if after:
                detail += f", after {after}"
            _add(entry, REFRESHED, "semantic_model", detail, None)
            totals[REFRESHED] = totals.get(REFRESHED, 0) + 1
            continue
        kind = "folder" if node.primitive_kind == PYTHON_FOLDER else "table"
        shown = f"{name} (after {after})" if after else name
        if report.reload:
            reloaded = True
            consequence, detail = DROPPED_DATA, "emptied and reloaded from the start"
        else:
            consequence, detail = LOADED, None
        _add(entry, consequence, kind, detail, shown)
        totals[consequence] = totals.get(consequence, 0) + 1

    for message in report.messages:
        if message.severity != "info":
            warnings.append(message.message)
    if reloaded:
        warnings.insert(
            0,
            "--reload empties every selected table and resets its load progress, "
            "so each loads again from the start of its source. The rows there "
            "now are lost.",
        )

    notes = _waits(nodes, by_id, loads_after)
    notes.extend(_cycles(report, nodes, position))
    if report.left_out:
        count = len(report.left_out)
        noun = "object" if count == 1 else "objects"
        reason = f" ({report.left_out_reason})" if report.left_out_reason else ""
        notes.append(f"{count} {noun} left out{reason}.")

    command = "weaver load --reload" if report.reload else "weaver load"
    return {
        "command": "Load",
        "workspace": report.workspace,
        "items": [
            {key: value for key, value in entry.items() if not key.startswith("_")}
            for entry in items.values()
        ],
        "empty": "Nothing to load.",
        "warnings": warnings,
        "totals": totals,
        "notes": notes,
        "next": (
            f"Run {command} without --dry-run to apply this plan."
            if items and report.succeeded
            else None
        ),
    }


def _in_order(report) -> list:
    """The report's nodes in the order the plan dispatches them."""

    by_id = {node.node_id: node for node in report.nodes}
    ordered = [by_id[each] for each in report.order if each in by_id]
    listed = {node.node_id for node in ordered}
    return ordered + [node for node in report.nodes if node.node_id not in listed]


def _add(entry: dict, consequence: str, kind: str, detail, *names) -> None:
    """Add ``names`` to the item's group for one consequence, kind and detail."""

    key = (consequence, kind, detail)
    group = entry["_groups"].get(key)
    if group is None:
        group = {"consequence": consequence, "kind": kind, "names": [], "count": 0}
        if detail:
            group["detail"] = detail
        entry["_groups"][key] = group
        entry["groups"].append(group)
    group["count"] += len(names)
    group["names"].extend(name for name in names if name)


def _logical(node) -> tuple[str, str | None]:
    """The node's logical item, and the object's ``Schema.Object`` if it has one."""

    from .declaration.model import WeaverDocumentId
    from .errors import WeaverError

    text = node.logical_id or ""
    try:
        identity = WeaverDocumentId.parse(text)
    except (WeaverError, ValueError):
        item, _, name = text.rpartition("/")
        return item or text, name or None
    if identity.object_id is None or not identity.object_id.object:
        return str(identity.item), None
    return str(identity.item), identity.object_id.qualified


def _physical_name(target: str) -> str:
    """``Raw_LH`` from ``Lakehouse/Raw_LH``."""

    return target.partition("/")[2] or target


def _labelled(catalogue: str | None, item: str) -> str:
    return f"{catalogue}: {item}" if catalogue else item


def _after(upstream: list, *, catalogue, item: str) -> str:
    """What one load waits for: objects of its own item, other items by name."""

    names: list[str] = []
    for node in upstream:
        other, name = _logical(node)
        if node.catalogue == catalogue and other == item and name:
            shown = name
        else:
            shown = _labelled(node.catalogue, other)
        if shown not in names:
            names.append(shown)
    return _first_few(names)


def _first_few(names: list[str]) -> str:
    if len(names) <= _AFTER_LIMIT + 1:
        return ", ".join(names)
    rest = len(names) - _AFTER_LIMIT
    return f"{', '.join(names[:_AFTER_LIMIT])} and {rest} more"


def _waits(nodes, by_id: Mapping, loads_after) -> list[str]:
    """One short note for each item an endpoint refresh or publication holds up.

    A publication is one wait per Warehouse table, so the waits on one
    Warehouse share one note.
    """

    waits: dict[tuple, list[str]] = {}
    for node in nodes:
        if node.primitive_kind not in _BARRIERS:
            continue
        readers = waits.setdefault(
            (node.primitive_kind, node.catalogue, node.physical_target), []
        )
        for each in loads_after(node.node_id):
            reader = by_id[each]
            label = _labelled(reader.catalogue, _logical(reader)[0])
            if label not in readers:
                readers.append(label)
    notes = []
    for (kind, catalogue, physical), readers in waits.items():
        if not readers:
            continue
        who = _first_few(readers)
        verb = "waits" if len(readers) == 1 else "wait"
        target = _labelled(catalogue, _physical_name(physical))
        if kind == ENDPOINT_REFRESH:
            notes.append(f"{who} {verb} for the SQL endpoint of {target} to refresh.")
        else:
            notes.append(f"{who} {verb} for {target}'s tables to reach OneLake.")
    return notes


def _cycles(report, nodes, position) -> list[str]:
    """A note for each set of loads that read one another, in dispatch order."""

    loads = {
        node.node_id: node for node in nodes if node.primitive_kind not in _BARRIERS
    }
    notes = []
    edges = [(a, b) for a, b in report.edges if a in position and b in position]
    for members in Graph(position, edges).cycles:
        named = sorted(
            (each for each in members if each in loads), key=position.__getitem__
        )
        if len(named) < 2:
            continue
        nodes_in = [loads[each] for each in named]
        places = {(node.catalogue, _logical(node)[0]) for node in nodes_in}
        labels = []
        for node in nodes_in:
            item, name = _logical(node)
            label = name or _labelled(node.catalogue, item)
            if len(places) > 1 and name:
                label = f"{_labelled(node.catalogue, item)} {name}"
            labels.append(label)
        joined = f"{', '.join(labels[:-1])} and {labels[-1]}"
        notes.append(
            f"{joined} read one another, so each loads once and {labels[0]} reads "
            f"what {labels[-1]} loaded before."
        )
    return notes
