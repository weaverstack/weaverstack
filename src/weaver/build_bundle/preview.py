"""Read-only presentation of the canonical Build plan."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Mapping

from ..declaration.model import FILE_SHAPE, FILES, LAKEHOUSE, TABLES
from ..dry_run import (
    CREATED,
    DROPPED_DATA,
    DROPPED_DEFINITION,
    KEPT,
    MATERIALISED,
    PROHIBIT_REBUILD,
    UPDATED,
    is_runtime,
    render_plan,
)
from ..etl import ETL_SCHEMA
from ..mutation.models import MutationPlan
from ..mutation.serialization import freeze_value, thaw_value
from ..representation import ReportAlias
from .models import (
    DROP_FOLDER,
    DROP_SHORTCUT,
    DROP_TABLE,
    PRUNE_FOLDER,
    PRUNE_TABLE,
)

#: Summary categories, in presentation order: the shared dry-run vocabulary.
SUMMARY_CATEGORIES = (
    DROPPED_DATA,
    DROPPED_DEFINITION,
    CREATED,
    UPDATED,
    MATERIALISED,
    KEPT,
)
#: Removals that delete stored content. A shortcut removal keeps its source, and
#: a view, procedure, file or schema removal takes only a definition.
_CONTENT_REMOVALS = frozenset({DROP_TABLE, PRUNE_TABLE, DROP_FOLDER, PRUNE_FOLDER})
_CONTENT_KINDS = frozenset({"table", "folder", "folder_schema"})
_FOLDER_KINDS = frozenset({"folder", "folder_schema"})
#: Power BI deployments carry no physical change rows; each replaces its item.
_DEPLOYMENTS = {"semantic_model": "semantic_model", "report_definition": "report"}


@dataclass(frozen=True)
class BuildPreview(ReportAlias):
    plan: MutationPlan
    objects: tuple

    def to_mapping(self) -> dict:
        envelope = thaw_value(self.plan.build_envelope or {})
        assert isinstance(envelope, dict)
        objects = [thaw_value(value) for value in self.objects]
        changes = defaultdict(list)
        for target_id, values in envelope.get("target_changes", {}).items():
            for change in values:
                changes[change["action_id"]].append({"target_id": target_id, **change})
        target_kinds = {target.id: target.kind for target in self.plan.targets}
        removals = {
            _physical_key({"target_id": target_id, **change}, target_kinds)
            for target_id, values in envelope.get("target_changes", {}).items()
            for change in values
            if change["effect"] == "remove"
        }
        removed_nodes = {
            action.resource_node_id
            for _, _, action in self.plan.actions()
            if action.kind.startswith(("drop_", "delete_file"))
            and action.resource_node_id is not None
        }
        actions = [
            _describe_action(
                action,
                sequence,
                batch,
                changes[action.id],
                objects,
                envelope,
                removals,
                removed_nodes,
                target_kinds,
            )
            for sequence, batch, action in self.plan.actions()
            if action.executor != "completion_gate"
        ]
        return {
            "plan": self.plan.to_mapping(),
            "objects": objects,
            "actions": actions,
            "no_op": not actions,
            "destructive": any(a["destructive"] for a in actions),
            "uncertain": any(a["uncertainty"] for a in actions),
            "certification": envelope.get(
                "certification",
                {
                    "withdraw_before_work": [],
                    "publish_after_success": [],
                    "remove_on_publication": [],
                },
            ),
            "validation_definitions": envelope.get(
                "validation_definitions", {"publish": [], "remove": []}
            ),
            "runtime_state": envelope.get("runtime_state", []),
            "runtime_state_established": envelope.get("runtime_state_established", []),
            "omitted_nodes": envelope.get("omitted_nodes", []),
            "execution_runtime_checked": False,
        }

    def summary(self) -> str:
        """The dry-run text: what the Build changes, item by item."""

        return render_plan(
            plan_frame(self.to_mapping(), self.plan.execution.workspace_name)
        )

    def __str__(self) -> str:
        return self.summary()


def physical_summary(preview: Mapping) -> dict:
    """Group a preview mapping's physical effects by item, category and kind.

    ``preview`` is :meth:`BuildPreview.to_mapping`. Every change to one physical
    object is merged first, so a table dropped and recreated is one data-losing
    drop rather than a drop and a create. Categories are the shared dry-run
    vocabulary in :mod:`weaver.dry_run`:

    - ``dropped_data``: an authored table or folder whose content is deleted, never
      Weaver's generated runtime folders under ``_``; ``detail`` is
      ``rebuilt`` when the build recreates it empty, otherwise ``removed``.
    - ``dropped_definition``: a view, procedure, file, schema or runtime reference
      removed without replacement; ``detail`` is ``shortcut`` for a shortcut
      removal, whose source content is retained.
    - ``created``: an object the target does not have.
    - ``updated``: a definition replaced or rewritten while content is kept,
      including a deployed semantic model (``detail`` ``model_data``, because
      Fabric may purge its data) or Report.
    - ``materialised``: a mirror shortcut copied into the destination; the
      source is retained.
    - ``kept``: a Prohibit rebuild object the Build would otherwise rebuild.

    A Prohibit rebuild object that a removal reaches stays in its drop group,
    and the group's ``protected`` lists its name. ``protected_dropped`` names
    every such object by identity.

    ``left_out`` counts the objects the plan does not touch.
    """

    plan = preview["plan"]
    targets = {target["id"]: target for target in plan["targets"]}
    facts: dict[tuple, dict] = {}

    def fact(key):
        return facts.setdefault(
            key,
            {"removals": set(), "adds": set(), "materialise": False, "ids": set()},
        )

    removed_identities = set()
    for action in preview["actions"]:
        deployment = _DEPLOYMENTS.get(action["kind"])
        if deployment and not action["physical_changes"]:
            target = targets[action["target_id"]]
            fact((action["target_id"], deployment, target["item_name"]))["adds"].add(
                "replace"
            )
        for change in action["physical_changes"]:
            name = change["name"]
            if change["object_kind"] == "runtime_reference":
                name = f"_.{name}"
            entry = fact((change["target_id"], change["object_kind"], name))
            if change["classification"] == "materialise":
                entry["materialise"] = True
            elif change["effect"] == "remove":
                entry["removals"].add(action["kind"])
                if change["object_id"]:
                    removed_identities.add(change["object_id"])
                    entry["ids"].add(change["object_id"])
            else:
                entry["adds"].add(change["classification"])

    selection = plan.get("build_envelope", {}).get("selection", {})
    prohibited = set(selection.get("prohibited", ()))
    groups: dict[str, dict[tuple, list[str]]] = defaultdict(lambda: defaultdict(list))
    protected: dict[str, dict[tuple, set[str]]] = defaultdict(lambda: defaultdict(set))
    for (target_id, kind, name), entry in facts.items():
        category, detail = _summary_category(kind, name, entry)
        key = (category, kind, detail)
        groups[target_id][key].append(name)
        if entry["ids"] & prohibited:
            protected[target_id][key].add(name)

    observed = plan.get("build_envelope", {}).get("observed_physical_types", {})
    for obj in preview["objects"]:
        if obj["identity"] not in prohibited or obj["identity"] in removed_identities:
            continue
        kind = observed.get(obj["identity"]) or (
            "folder" if obj["physical_area"] == FILES else "table"
        )
        groups[obj["target_id"]][(KEPT, kind, None)].append(obj["physical_name"])

    order = {category: n for n, category in enumerate(SUMMARY_CATEGORIES)}
    items = []
    for target_id, target in targets.items():
        if target_id not in groups:
            continue
        logical = (
            f"{target['logical_item_type']}/{target['logical_item_name']}"
            if target.get("logical_item_type")
            else None
        )
        items.append(
            {
                "item": logical,
                "target": target["item_name"],
                "target_id": target_id,
                "groups": [
                    {
                        "category": category,
                        "object_kind": kind,
                        "detail": detail,
                        "names": sorted(names, key=str.casefold),
                        "protected": sorted(
                            protected[target_id][(category, kind, detail)],
                            key=str.casefold,
                        ),
                    }
                    for (category, kind, detail), names in sorted(
                        groups[target_id].items(),
                        key=lambda pair: (
                            order[pair[0][0]],
                            pair[0][1],
                            pair[0][2] or "",
                        ),
                    )
                ],
            }
        )
    counts = Counter()
    for item in items:
        for group in item["groups"]:
            counts[group["category"]] += len(group["names"])
    return {
        "items": items,
        "protected_dropped": sorted(prohibited & removed_identities),
        "counts": {category: counts[category] for category in SUMMARY_CATEGORIES},
        # Unchanged objects nothing selected, and objects of unbound items.
        "left_out": len(preview["omitted_nodes"])
        + sum(
            1
            for obj in preview["objects"]
            if obj["classification"] == "unchanged"
            and not obj.get("selected_for_build")
            and not obj.get("selected_for_drop")
        ),
        "no_op": preview["no_op"],
    }


#: What each group says beside its count, including what it keeps.
_DETAILS = {
    (DROPPED_DATA, "rebuilt"): "recreated empty for the next load to refill",
    (DROPPED_DATA, "removed"): "removed along with the data",
    (DROPPED_DEFINITION, "shortcut"): "source data kept",
    (UPDATED, "model_data"): "redeployed; Power BI may clear model data until "
    "the next refresh",
    (MATERIALISED, None): "copied from the mirror source",
    (KEPT, None): PROHIBIT_REBUILD,
}


def plan_frame(preview: Mapping, workspace: str | None) -> dict:
    """The shared dry-run structure for a Build preview mapping.

    Weaver's own ``_`` objects are left out of the items and the totals.
    """

    summary = physical_summary(preview)
    items = []
    totals = dict.fromkeys(SUMMARY_CATEGORIES, 0)
    refilled = 0
    for item in summary["items"]:
        groups = []
        for group in item["groups"]:
            category, kind, detail = (
                group["category"],
                group["object_kind"],
                group["detail"],
            )
            if kind == "runtime_reference":
                continue
            authored = [name for name in group["names"] if not is_runtime(name)]
            if not authored:
                continue
            totals[category] += len(authored)
            if detail == "rebuilt":
                refilled += len(authored)
            text = _DETAILS.get((category, detail))
            if category == UPDATED and kind in _CONTENT_KINDS:
                text = "content kept"
            # A Prohibit rebuild object a removal reaches leads its group, so the
            # name cap never hides it.
            protected = set(group["protected"])
            names = [f"{name} ({PROHIBIT_REBUILD})" for name in group["protected"]]
            names += [name for name in authored if name not in protected]
            groups.append(
                {
                    "consequence": category,
                    "kind": f"{kind}_shortcut" if detail == "shortcut" else kind,
                    "detail": text,
                    "names": names,
                }
            )
        if groups:
            items.append(
                {"item": item["item"], "target": item["target"], "groups": groups}
            )
    notes = []
    if summary["left_out"]:
        notes.append(
            f"{summary['left_out']} "
            f"{'object' if summary['left_out'] == 1 else 'objects'} "
            "left out (unchanged or not selected)."
        )
    next_action = None
    if not summary["no_op"]:
        next_action = "Run weaver build without --dry-run to apply this plan"
        if refilled:
            next_action += ", then weaver load to refill what it empties"
        next_action += "."
    return {
        "command": "Build",
        "workspace": workspace,
        "items": items,
        "empty": "No changes."
        if summary["no_op"]
        else "No changes to the project's objects.",
        "totals": totals,
        "notes": notes,
        "next": next_action,
    }


def _runtime_folder(kind, name) -> bool:
    """Whether a Files folder is Weaver's generated runtime code, such as ``_.Load``.

    Build regenerates the ``_`` Files schema, so removing it loses no data.
    """

    return kind in _FOLDER_KINDS and name.split(".", 1)[0] == ETL_SCHEMA


def _summary_category(kind, name, entry) -> tuple[str, str | None]:
    removals, adds = entry["removals"], entry["adds"]
    if entry["materialise"]:
        return MATERIALISED, None
    if (
        removals & _CONTENT_REMOVALS
        and kind in _CONTENT_KINDS
        and not _runtime_folder(kind, name)
    ):
        return DROPPED_DATA, "rebuilt" if adds else "removed"
    if removals and not adds:
        return DROPPED_DEFINITION, "shortcut" if removals == {DROP_SHORTCUT} else None
    if "create" in adds and not removals:
        return CREATED, None
    return UPDATED, "model_data" if kind == "semantic_model" else None


def _physical_key(change, target_kinds):
    name = (
        f"_.{change['name']}"
        if change["object_kind"] == "runtime_reference"
        else change["name"]
    )
    area = None
    if target_kinds[change["target_id"]] == "lakehouse":
        area = (
            FILES
            if change["object_kind"] in {"folder", "folder_schema", "file"}
            else TABLES
        )
    return change["target_id"], area, name


def _describe_action(
    action,
    sequence,
    batch,
    changes,
    objects,
    envelope,
    removals,
    removed_nodes,
    target_kinds,
):
    observed = envelope.get("observed_physical_types", {})
    described_changes = []
    for change in changes:
        target_id, area, physical_name = _physical_key(change, target_kinds)
        matching = [
            o["identity"]
            for o in objects
            if o["target_id"] == target_id
            and o["physical_name"] == physical_name
            and o["physical_area"] == area
            and not o["is_validation"]
        ]
        identity = (
            action.resource_node_id
            if action.resource_node_id in matching
            else next(iter(matching), action.resource_node_id)
        )
        if action.kind == "materialise_mirror":
            operation = "materialise"
        elif change["effect"] == "remove":
            operation = "drop"
        elif identity in observed:
            replacing = (
                identity in removed_nodes
                or (target_id, area, physical_name) in removals
            )
            operation = "replace" if replacing else "refresh"
        else:
            operation = "create"
        described_changes.append(
            {**change, "object_id": identity, "classification": operation}
        )
    operations = {c["classification"] for c in described_changes}
    if operations:
        classification = next(iter(operations)) if len(operations) == 1 else "mixed"
    elif action.kind.startswith(("drop_", "prune_", "delete_file")):
        classification = "drop"
    elif action.kind in {"semantic_model", "report_definition"}:
        classification = "replace"
    elif action.kind in {"semantic_readback", "report_readback"}:
        classification = "inspect"
    else:
        classification = "update"
    destructive = (
        "drop" in operations
        or classification == "drop"
        or action.kind in {"semantic_model", "report_definition"}
    )
    consequences = []
    unknowns = []
    if destructive:
        consequences.append("Remove existing target content or definition")
    if action.kind == "drop_shortcut":
        consequences = ["Remove the shortcut, retaining its source content"]
    if action.kind == "materialise_mirror":
        destructive = True
        if action.resource_node_id.startswith("Warehouse/"):
            consequences.extend(
                (
                    "Drop the destination wrapper View, retaining its source Table",
                    "CTAS source rows into a local Warehouse Table",
                )
            )
        elif "/Files/" in action.resource_node_id:
            consequences.extend(
                (
                    "Remove the destination shortcut, retaining its source content",
                    "Recursively copy source Folder contents into the disposable destination",
                )
            )
        else:
            consequences.extend(
                (
                    "Remove the destination shortcut, retaining its source content",
                    "SHALLOW CLONE the physical source Delta Table; development writes are local",
                    "Source VACUUM and retention can invalidate data files referenced by the shallow clone",
                )
            )
    if "refresh" in operations and action.kind in {
        "create_shortcut",
    }:
        consequences.append("Refresh existing pointers, retaining source content")
    if action.kind == "semantic_model":
        consequences.append(
            "Replace deployed model definition; Fabric may purge model data"
        )
        unknowns.append("Fabric model-data purge is determined at execution")
    if action.kind == "report_definition":
        consequences.append("Replace deployed Report definition")
    if action.executor in {"tsql", "spark_sql"} and action.kind in {
        "build_table",
        "build_view",
        "build_procedure",
    }:
        unknowns.append("Authored SQL effects are determined at execution")
    shape = envelope.get("table_shapes", {}).get(action.id)
    if shape and shape["query_shape_deferred"]:
        unknowns.append(
            "Spark SQL source-query columns and types are inspected at execution"
        )
    if shape and shape["authored_setup_deferred"]:
        unknowns.append("Authored Spark SQL setup effects are determined at execution")
    return {
        **action.to_mapping(),
        "target_id": batch.target_id,
        "description": sequence.description,
        "classification": classification,
        "physical_changes": described_changes,
        "physical_change": described_changes[0]
        if len(described_changes) == 1
        else None,
        "destructive": destructive,
        "consequences": consequences,
        "uncertainty": "; ".join(unknowns) or None,
        "table_shape": shape,
    }


def preview_build(plan, *, repository, bindings, state) -> BuildPreview:
    from ..etl import runtime_artefacts
    from .planner import certifiable_identities

    envelope = thaw_value(plan.build_envelope)
    assert isinstance(envelope, dict)
    selection = envelope["selection"]
    candidates = {
        str(i): i for i in certifiable_identities(repository, bindings.by_item)
    }
    registered = {
        str(i): i
        for i, document in state.catalogue.registered.items()
        if i.item in bindings.by_item and document.object_role != "source"
    }
    old_validations = {
        str(i): i for i in state.catalogue._validations() if i.item in bindings.by_item
    }
    definitions = envelope.get("validation_definitions", {"publish": [], "remove": []})
    published_definitions = {d["object_id"] for d in definitions["publish"]}
    removed_definitions = {d["object_id"] for d in definitions["remove"]}
    validation_ids = set(old_validations) | published_definitions | removed_definitions
    categories = (
        (
            "prohibited",
            set(selection["prohibited"]),
            "Prohibit Rebuild retains the existing object",
        ),
        (
            "new",
            set(selection["impact"]["new"]),
            "No certified object in the expected physical form",
        ),
        (
            "changed",
            set(selection["impact"]["changed"]),
            "Source, physical form or upstream generation changed",
        ),
        (
            "impacted",
            set(selection["impact"]["impacted_descendants"]),
            "Depends on changed selected work",
        ),
        (
            "removed",
            set(registered) - set(candidates),
            "No longer declared in the selected item",
        ),
    )
    artefacts = defaultdict(list)
    for artefact in runtime_artefacts(repository):
        if (
            artefact.is_validation
            and str(artefact.identity) in selection["selected_for_build"]
        ):
            artefacts[str(artefact.origin)].append(str(artefact.identity))
    objects = []
    for identity, logical in sorted(
        (registered | old_validations | candidates).items()
    ):
        classification, reason = next(
            (
                (label, reason)
                for label, values, reason in categories
                if identity in values
            ),
            ("unchanged", "Retained by the canonical Build selection"),
        )
        if identity in removed_definitions:
            classification, reason = (
                "removed",
                "Logical validation definition removed from catalogue publication",
            )
        elif identity in published_definitions:
            classification = "changed" if identity in old_validations else "new"
            reason = "Logical validation definition published by the canonical catalogue decision"
        elif identity in artefacts:
            classification, reason = (
                "impacted",
                "Definition retained; generated validation artefacts selected for replacement",
            )
        elif (
            classification == "unchanged"
            and identity in selection["selected_for_build"]
        ):
            reason = "Selected for deployment by the canonical Build selection"
        physical_name = (
            logical.object_id.qualified
            if hasattr(logical, "object_id")
            else logical.schema
        )
        area = None
        if logical.item.item_type == LAKEHOUSE and identity not in validation_ids:
            area = (
                FILES
                if getattr(logical, "is_files", False)
                or getattr(logical, "shape", None) == FILE_SHAPE
                else TABLES
            )
        objects.append(
            freeze_value(
                {
                    "identity": identity,
                    "classification": classification,
                    "reason": reason,
                    "target_id": bindings.by_item[logical.item].to_bound_target().id,
                    "physical_name": physical_name,
                    "physical_area": area,
                    "is_validation": identity in validation_ids,
                    "definition_published": identity in published_definitions,
                    "definition_removed": identity in removed_definitions,
                    "validation_artefacts_selected": sorted(
                        artefacts.get(identity, ())
                    ),
                    "selected_for_build": identity in selection["selected_for_build"],
                    "selected_for_drop": identity in selection["selected_for_drop"],
                }
            )
        )
    return BuildPreview(plan, tuple(objects))
