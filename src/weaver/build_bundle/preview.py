"""Read-only presentation of the canonical Build plan."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Mapping

from ..declaration.model import FILE_SHAPE, FILES, LAKEHOUSE, TABLES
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

#: Summary categories, in presentation order.
DROP_DATA = "drop_data"
DROP_DEFINITION = "drop_definition"
CREATE = "create"
UPDATE = "update"
MATERIALISE = "materialise"
PROTECTED = "protected"
SUMMARY_CATEGORIES = (
    DROP_DATA,
    DROP_DEFINITION,
    CREATE,
    UPDATE,
    MATERIALISE,
    PROTECTED,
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

    def describe(self) -> str:
        mapping = self.to_mapping()
        lines = [
            "Build plan (dry run)",
            f"  Workspace  {self.plan.execution.workspace_name}",
            "  Targets",
        ]
        for target in self.plan.targets:
            logical = (
                f"{target.logical_item_type}/{target.logical_item_name}"
                if target.logical_item_type
                else target.id
            )
            lines.append(f"    {logical} → {target.display}")
        if mapping["no_op"]:
            lines.append("  No changes")
        for obj in mapping["objects"]:
            lines.append(
                f"  {obj['classification']:<10} {obj['identity']}: {obj['reason']}"
            )
        for action in mapping["actions"]:
            marker = " [destructive]" if action["destructive"] else ""
            subject = action["resource_node_id"] or action["target_id"]
            lines.append(
                f"  {action['classification']:<10} {subject}"
                f" ({action['kind']}){marker}: {action['description']}"
            )
            for change in action["physical_changes"]:
                lines.append(
                    f"    {change['classification']}: {change['target_id']}/"
                    f"{change['object_kind']}/{change['name']}"
                )
            for consequence in action["consequences"]:
                lines.append(f"    {consequence}")
            if action["uncertainty"]:
                lines.append(f"    Unknown: {action['uncertainty']}")
            shape = action["table_shape"]
            if shape and shape["declared_columns"] is not None:
                lines.append(f"    Declared columns: {shape['declared_columns']}")
        for name in ("runtime_state", "runtime_state_established"):
            for state in mapping[name]:
                lines.append(f"  {name}: {state['table']} {state['rows']}")
        for when, identities in mapping["certification"].items():
            for identity in identities:
                lines.append(f"  Certification {when}: {identity}")
        for when, definitions in mapping["validation_definitions"].items():
            for definition in definitions:
                lines.append(
                    f"  Validation definition {when}: {definition['object_id']}"
                )
        for node in mapping["omitted_nodes"]:
            lines.append(
                f"  Omitted {node['node_id']}: {node.get('detail') or node['reason']}"
            )
        lines.extend(
            (
                "  Execution runtime compatibility not checked",
                f"  Bundle  {self.plan.bundle_id}",
            )
        )
        return "\n".join(lines)


def physical_summary(preview: Mapping) -> dict:
    """Group a preview mapping's physical effects by item, category and kind.

    ``preview`` is :meth:`BuildPreview.to_mapping`. Every change to one physical
    object is merged first, so a table dropped and recreated is one data-losing
    drop rather than a drop and a create. Categories:

    - ``drop_data``: an authored table or folder whose content is deleted, never
      Weaver's generated runtime folders under ``_``; ``detail`` is
      ``rebuilt`` when the build recreates it empty, otherwise ``removed``.
    - ``drop_definition``: a view, procedure, file, schema or runtime reference
      removed without replacement; ``detail`` is ``shortcut`` for a shortcut
      removal, whose source content is retained.
    - ``create``: an object the target does not have.
    - ``update``: a definition replaced or rewritten while content is kept,
      including a deployed semantic model (``detail`` ``model_data``, because
      Fabric may purge its data) or Report.
    - ``materialise``: a mirror shortcut copied into the destination; the
      source is retained.
    - ``protected``: a Prohibit rebuild object. ``protected_dropped`` names any
      such object that a removal would reach.
    """

    plan = preview["plan"]
    targets = {target["id"]: target for target in plan["targets"]}
    facts: dict[tuple, dict] = {}

    def fact(key):
        return facts.setdefault(
            key, {"removals": set(), "adds": set(), "materialise": False}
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
            else:
                entry["adds"].add(change["classification"])

    groups: dict[str, dict[tuple, list[str]]] = defaultdict(lambda: defaultdict(list))
    for (target_id, kind, name), entry in facts.items():
        category, detail = _summary_category(kind, name, entry)
        groups[target_id][(category, kind, detail)].append(name)

    selection = plan.get("build_envelope", {}).get("selection", {})
    prohibited = set(selection.get("prohibited", ()))
    observed = plan.get("build_envelope", {}).get("observed_physical_types", {})
    for obj in preview["objects"]:
        if obj["identity"] not in prohibited:
            continue
        kind = observed.get(obj["identity"]) or (
            "folder" if obj["physical_area"] == FILES else "table"
        )
        groups[obj["target_id"]][(PROTECTED, kind, None)].append(obj["physical_name"])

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
        "objects": dict(Counter(obj["classification"] for obj in preview["objects"])),
        "certification": {
            when: len(identities)
            for when, identities in preview["certification"].items()
        },
        "validation_definitions": {
            when: len(definitions)
            for when, definitions in preview["validation_definitions"].items()
        },
        "omitted": len(preview["omitted_nodes"]),
        "uncertain_actions": sum(1 for a in preview["actions"] if a["uncertainty"]),
        "no_op": preview["no_op"],
    }


def _runtime_folder(kind, name) -> bool:
    """Whether a Files folder is Weaver's generated runtime code, such as ``_.Load``.

    Build regenerates the ``_`` Files schema, so removing it loses no data.
    """

    return kind in _FOLDER_KINDS and name.split(".", 1)[0] == ETL_SCHEMA


def _summary_category(kind, name, entry) -> tuple[str, str | None]:
    removals, adds = entry["removals"], entry["adds"]
    if entry["materialise"]:
        return MATERIALISE, None
    if (
        removals & _CONTENT_REMOVALS
        and kind in _CONTENT_KINDS
        and not _runtime_folder(kind, name)
    ):
        return DROP_DATA, "rebuilt" if adds else "removed"
    if removals and not adds:
        return DROP_DEFINITION, "shortcut" if removals == {DROP_SHORTCUT} else None
    if "create" in adds and not removals:
        return CREATE, None
    return UPDATE, "model_data" if kind == "semantic_model" else None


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
