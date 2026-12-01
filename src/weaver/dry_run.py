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

Weaver's own objects under the ``_`` schema are machinery a plan never lists;
``--json`` carries them.
"""

from __future__ import annotations

from typing import Iterable, Mapping

from .etl import ETL_SCHEMA

#: Names listed under one count; ``--json`` carries every name.
NAME_LIMIT = 10

DROPPED_DATA = "dropped_data"
DROPPED_DEFINITION = "dropped_definition"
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


def is_runtime(name: str) -> bool:
    """Whether a physical name is Weaver's own, under the ``_`` schema.

    A plan leaves these out; they are Weaver's machinery, not the project's.
    """

    return (
        name == ETL_SCHEMA
        or name.startswith(f"{ETL_SCHEMA}.")
        or name.startswith(f"{ETL_SCHEMA}/")
    )


def heading(command: str, workspace: str | None, *, dry_run: bool = True) -> str:
    text = f"{command} plan (dry run)" if dry_run else f"{command} plan"
    return f"{text} — Workspace {workspace}" if workspace else text


def item_heading(item: str | None, target: str) -> str:
    return f"{item} → {target}" if item and item != target else target


def capped(names: Iterable[str], limit: int = NAME_LIMIT) -> list[str]:
    """Up to ``limit`` names, then ``and N more``."""

    names = list(names)
    if len(names) <= limit:
        return names
    return [*names[:limit], f"and {len(names) - limit} more"]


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
            line = counted(group["kind"], group.get("count", len(names)))
            if group.get("detail"):
                line += f", {group['detail']}"
            lines.append(f"    {line}")
            lines.extend(f"      {name}" for name in capped(names))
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
