"""What a Build does to each object a person authored, as its planner decided.

The planner emits one :class:`PlannedEffect` where it classifies an object, and
prune emits one for every object it removes. A dry run groups them into the
shared frame in :mod:`weaver.dry_run`. Weaver's own runtime machinery, the
catalogue and the actions that only order or certify work emit none; ``--json``
carries every action.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass

from ..dry_run import CONSEQUENCES

#: Group details, so the planner and the tests share one spelling.
REBUILT = "recreated empty for the next load to refill"
REMOVED = "removed along with the data"
CONTENT_KEPT = "content kept"
SOURCE_KEPT = "source data kept"
REPLACED_BY_SHORTCUT = "replaced by a shortcut, data lost"
MODEL_DATA = "redeployed; Power BI may clear model data until the next refresh"
MIRROR_COPY = "copied from the mirror source"
DATA_LOST = "data lost"
SHORTCUT_ONLY = f"shortcut only; {SOURCE_KEPT}"
DEFINITION_ONLY = "definition only"
SCHEMA_WITH_TABLES = "with the tables in it, data lost"
#: A schema holding table shortcuts and owned tables. Each table is listed with
#: what it loses.
SCHEMA_WITH_SOME_SHORTCUTS = (
    "with the tables in it; data lost in the tables that are not shortcuts"
)
SCHEMA_WITH_VIEWS = "with the views in it"
AREA_WITH_FOLDERS = "with every folder in it, data lost"
#: A schema or Files schema whose tables or Folders are all shortcuts: removing
#: it removes only them, and their sources keep the data.
WITH_SHORTCUTS = f"with the shortcuts in it; {SOURCE_KEPT}"
#: A Files schema holding shortcuts and owned folders. Each folder is listed
#: with what it loses.
AREA_WITH_SOME_SHORTCUTS = (
    "with every folder in it; data lost in the folders that are not shortcuts"
)
LAST_REJECTS = "the last load's rejects"
LAST_STAGING = "the last load's staging"

#: What a load leaves beside its object, by suffix: Build reconciles it away.
LOAD_LEFTOVERS = {"_reject": LAST_REJECTS, "_staging": LAST_STAGING}


def leftover_of(name: str, owners: Collection[str]) -> str | None:
    """The detail for a table or folder a load left beside its object.

    ``owners`` holds the folded names of the managed objects of the same kind.
    A name with a load's suffix is a leftover only beside one of them; any
    other is the user's own data.
    """

    folded = name.casefold()
    for suffix, detail in LOAD_LEFTOVERS.items():
        if folded.endswith(suffix) and folded[: -len(suffix)] in owners:
            return detail
    return None


def pointer_replaced(kind: str, *, warehouse: bool = False) -> str:
    """The detail for a shortcut or borrowed view replaced by an empty object.

    A Warehouse borrows through a view over the source; a Lakehouse through a
    shortcut.
    """

    pointer = "view over the source" if warehouse else "shortcut"
    return f"{pointer} replaced by empty {kind}; {SOURCE_KEPT}"


@dataclass(frozen=True)
class PlannedEffect:
    """One consequence of a Build for one authored or pruned object.

    ``target_id`` is the plan target the object lives in, ``consequence`` a
    :mod:`weaver.dry_run` consequence and ``kind`` one of its nouns. ``name`` is
    the physical name a person recognises, such as ``DWG.Customer``.
    ``protected`` marks a Prohibit rebuild object, and ``needs_load`` an object
    the Build leaves empty for the next load to fill. ``reason`` says why the
    Build reached the object: ``changed``, ``--rebuild``, ``impact from
    Sales.Order`` or the instruction that kept it.
    """

    target_id: str
    consequence: str
    kind: str
    name: str
    detail: str | None = None
    protected: bool = False
    needs_load: bool = False
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.consequence not in CONSEQUENCES:
            raise ValueError(f"unknown dry-run consequence {self.consequence!r}")

    def to_mapping(self) -> dict:
        return {
            "target_id": self.target_id,
            "consequence": self.consequence,
            "kind": self.kind,
            "name": self.name,
            "detail": self.detail,
            "protected": self.protected,
            "needs_load": self.needs_load,
            "reason": self.reason,
        }


__all__ = ["PlannedEffect"]
