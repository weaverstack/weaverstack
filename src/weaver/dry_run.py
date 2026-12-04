"""One frame for every dry-run plan a person reads.

A command turns its plan into the plain structure :func:`render_plan` accepts,
and its dry-run result returns that text from ``summary()``. The CLI prints it;
a notebook gets the same text. ``--json`` stays each command's full mapping.

The structure::

    {
        "command": "Build",
        "workspace": "Demo",
        "items": [
            {
                "item": "Lakehouse/Sales",      # logical name, or None
                "target": "Sales_LH",           # physical item name
                "groups": [
                    {
                        "consequence": DROPPED_DATA,
                        "kind": "table",
                        "detail": "recreated empty for the next load to refill",
                        "names": ["DWG.Customer", "DWG.Summary"],
                    },
                ],
            },
        ],
        "empty": "No changes.",                 # said when there are no items
        "warnings": ["..."],                    # what a person must know first
        "totals": {DROPPED_DATA: 2, UPDATED: 1},
        "notes": ["24 objects left out (unchanged or not selected)."],
        "next": "Run weaver build without --dry-run to apply this plan.",
    }

A group may give ``count`` instead of, or as well as, ``names`` when only a
number is known, or ``text`` in place of a kind and count when what it states
is not a number of objects ("the Lakehouse and all its data"). Every key except
``command``, ``workspace`` and ``items`` is optional, and a zero total is left
out. ``"dry_run": False`` renders the same plan as a preview before a
confirmation: the heading drops "(dry run)" and the closing lines are left off.

A command lists what a person authored or holds in the item. Weaver's own
machinery stays out of the frame, and ``--json`` carries every action.
"""

from __future__ import annotations

from typing import Iterable, Mapping

#: Names listed under one count; ``--json`` carries every name.
NAME_LIMIT = 10

DROPPED_DATA = "dropped_data"
DROPPED_DEFINITION = "dropped_definition"
#: Recorded run state, such as load progress and statuses, rather than data.
DROPPED_STATE = "dropped_state"
PRUNED = "pruned"
CREATED = "created"
UPDATED = "updated"
LOADED = "loaded"
REFRESHED = "refreshed"
RUN = "run"
MATERIALISED = "materialised"
BORROWED = "borrowed"
KEPT = "kept"

#: The consequence vocabulary, in presentation order: what the command does.
CONSEQUENCES = {
    DROPPED_DATA: "Drop, data lost",
    DROPPED_DEFINITION: "Drop, definition only",
    DROPPED_STATE: "Drop, run state",
    PRUNED: "Prune",
    CREATED: "Create",
    UPDATED: "Update",
    LOADED: "Load",
    REFRESHED: "Refresh",
    RUN: "Run",
    MATERIALISED: "Materialise (source kept)",
    BORROWED: "Borrow from the source",
    KEPT: "Keep",
}

#: How a plan marks a Prohibit rebuild object a removal reaches.
PROHIBIT_REBUILD = "Prohibit rebuild"

KIND_NOUNS = {
    "table": ("table", "tables"),
    "table_shortcut": ("table shortcut", "table shortcuts"),
    "view": ("view", "views"),
    "folder": ("folder", "folders"),
    "folder_shortcut": ("folder shortcut", "folder shortcuts"),
    "schema_shortcut": ("schema shortcut", "schema shortcuts"),
    "folder_schema": ("Files schema", "Files schemas"),
    "file": ("file", "files"),
    "stored_procedure": ("procedure", "procedures"),
    "schema": ("schema", "schemas"),
    "runtime_reference": ("runtime shortcut", "runtime shortcuts"),
    "semantic_model": ("semantic model", "semantic models"),
    "report": ("report", "reports"),
    "catalogue": ("catalogue", "catalogues"),
    "object": ("object", "objects"),
    "shortcut": ("shortcut", "shortcuts"),
    "relationship": ("relationship", "relationships"),
    "role": ("role", "roles"),
    "perspective": ("perspective", "perspectives"),
    "culture": ("culture", "cultures"),
    "expression": ("shared expression", "shared expressions"),
    "data_source": ("data source", "data sources"),
    "function": ("function", "functions"),
    "load_progress": ("load progress record", "load progress records"),
    "load_status": ("load status", "load statuses"),
    "test_status": ("test status", "test statuses"),
    "log_entry": ("log entry", "log entries"),
    "test": ("test", "tests"),
    "assumption": ("assumption", "assumptions"),
    "load_statistic": ("load statistic", "load statistics"),
}

CLOSING = ("Nothing was changed.", "--json gives every action.")


def noun(kind: str, count: int) -> str:
    """``kind`` as a noun agreeing with ``count``."""

    singular, plural = KIND_NOUNS.get(kind, (kind, f"{kind}s"))
    return singular if count == 1 else plural


def counted(kind: str, count: int) -> str:
    return f"{count} {noun(kind, count)}"


def heading(command: str, workspace: str | None, *, dry_run: bool = True) -> str:
    text = f"{command} plan (dry run)" if dry_run else f"{command} plan"
    return f"{text} — Workspace {workspace}" if workspace else text


def item_heading(item: str | None, target: str) -> str:
    return f"{item} → {target}" if item and item != target else target


def capped(
    names: Iterable[str], limit: int = NAME_LIMIT, *, count: int | None = None
) -> list[str]:
    """Up to ``limit`` names, then ``and N more``.

    ``count`` is how many there are when ``names`` lists only some of them.
    """

    names = list(names)
    shown = names[:limit]
    remaining = (len(names) if count is None else count) - len(shown)
    return [*shown, f"and {remaining} more"] if remaining > 0 else shown


def render_plan(plan: Mapping) -> str:
    """The text of one dry-run plan; see the module docstring for ``plan``."""

    dry_run = plan.get("dry_run", True)
    lines = [heading(plan["command"], plan.get("workspace"), dry_run=dry_run)]
    items = plan["items"]
    if not items and plan.get("empty"):
        lines.extend(("", plan["empty"]))
    for item in items:
        lines.extend(("", item_heading(item.get("item"), item["target"])))
        consequence = None
        for group in sorted(
            item.get("groups", ()), key=lambda g: _rank(g["consequence"])
        ):
            if group["consequence"] != consequence:
                consequence = group["consequence"]
                lines.append(f"  {CONSEQUENCES[consequence]}")
            names = list(group.get("names", ()))
            if "text" in group:
                lines.append(f"    {group['text']}")
                continue
            count = group.get("count", len(names))
            line = counted(group["kind"], count)
            if group.get("detail"):
                line += f", {group['detail']}"
            lines.append(f"    {line}")
            if names:
                lines.extend(f"      {name}" for name in capped(names, count=count))
    if plan.get("warnings"):
        lines.append("")
        lines.extend(plan["warnings"])
    totals = [(c, n) for c, n in _ordered(plan.get("totals", {})) if n]
    if totals:
        width = max(len(CONSEQUENCES[c]) for c, _ in totals)
        lines.extend(("", "Totals"))
        lines.extend(f"  {CONSEQUENCES[c]:<{width}}  {n:>5}" for c, n in totals)
    if plan.get("notes"):
        lines.append("")
        lines.extend(plan["notes"])
    if plan.get("next") or dry_run:
        lines.append("")
    if plan.get("next"):
        lines.append(plan["next"])
    if dry_run:
        lines.extend(CLOSING)
    return "\n".join(lines)


def _rank(consequence: str) -> int:
    return list(CONSEQUENCES).index(consequence)


def _ordered(counts: Mapping[str, int]) -> list[tuple[str, int]]:
    return sorted(counts.items(), key=lambda pair: _rank(pair[0]))


class DryRunText:
    """The one text contract of every command's result.

    A dry run's ``summary()`` and ``str()`` are its plan in the shared frame. An
    executed result never reads as a plan: both are its ``repr``, and its
    ``to_mapping()`` holds what it did.
    """

    dry_run: bool

    def dry_run_frame(self) -> Mapping:
        """The plain structure :func:`render_plan` renders for this dry run."""

        raise NotImplementedError

    def summary(self) -> str:
        return render_plan(self.dry_run_frame()) if self.dry_run else repr(self)

    def __str__(self) -> str:
        return self.summary() if self.dry_run else repr(self)
