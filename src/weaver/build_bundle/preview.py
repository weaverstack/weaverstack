"""Read-only presentation of the canonical Build plan."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from ..declaration.model import FILE_SHAPE, FILES, LAKEHOUSE, TABLES
from ..dry_run import PROHIBIT_REBUILD, render_plan
from ..etl import ETL_SCHEMA
from ..mutation.models import MutationPlan
from ..mutation.serialization import freeze_value, thaw_value
from ..representation import ReportAlias
from .effects import MIRROR_COPY, PlannedEffect


@dataclass(frozen=True)
class BuildPreview(ReportAlias):
    plan: MutationPlan
    objects: tuple
    #: What the planner decided for each authored or pruned object.
    effects: tuple[PlannedEffect, ...] = ()
    #: Authored objects the plan leaves as they are, or does not select.
    left_out: int = 0

    @property
    def directives(self):
        """What the Build was asked to rebuild and where impact stops, resolved."""

        from .policy import BuildDirectives

        envelope = thaw_value(self.plan.build_envelope or {})
        selection = envelope.get("selection", {}) if isinstance(envelope, dict) else {}
        return BuildDirectives.from_mapping(selection.get("directives"))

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
            "effects": [effect.to_mapping() for effect in self.effects],
            "directives": self.directives.to_mapping()["directives"],
            "execution_runtime_checked": False,
        }

    @property
    def no_op(self) -> bool:
        return not any(
            action.executor != "completion_gate" for _, _, action in self.plan.actions()
        )

    def summary(self) -> str:
        """The dry-run text: what the Build changes, item by item."""

        return render_plan(plan_frame(self))

    def __str__(self) -> str:
        return self.summary()


#: The stage that installs the load and test artefacts Weaver generates.
RUNTIME_STAGE = "install runtime artefacts"


def plan_frame(preview: BuildPreview) -> dict:
    """The shared dry-run structure for a Build preview."""

    return effects_frame(
        preview.effects,
        preview.plan.targets,
        preview.plan.execution.workspace_name,
        no_op=preview.no_op,
        left_out=preview.left_out,
        runtime=runtime_installs(preview.plan),
        policy=policy_notes(preview.directives),
    )


def runtime_installs(plan) -> int:
    """How many generated load and test artefacts the plan installs.

    They are Weaver's, so they emit no effect, but a Build that reinstalls
    hundreds of them takes visibly longer than its effects suggest.
    """

    return sum(
        1
        for sequence, _batch, action in plan.actions()
        if sequence.description == RUNTIME_STAGE
        and not action.id.startswith("runtime-remove-")
    )


def effects_frame(
    effects,
    targets,
    workspace: str | None,
    *,
    no_op: bool,
    left_out: int = 0,
    runtime: int = 0,
    policy=(),
) -> dict:
    """Group the planner's ``effects`` by item into :mod:`weaver.dry_run`'s frame.

    Effects group by target, consequence, kind and detail, and items follow the
    plan's ``targets``. A Prohibit rebuild object leads its group, marked, so
    the name cap never hides it.
    """

    groups: dict[str, dict[tuple, list[PlannedEffect]]] = {}
    for effect in effects:
        key = (effect.consequence, effect.kind, effect.detail)
        groups.setdefault(effect.target_id, {}).setdefault(key, []).append(effect)
    items = []
    totals: dict[str, int] = {}
    for target in targets:
        grouped = groups.get(target.id)
        if not grouped:
            continue
        rendered = []
        for (consequence, kind, detail), members in sorted(
            grouped.items(), key=lambda pair: (pair[0][1], pair[0][2] or "")
        ):
            ordered = sorted(
                members, key=lambda e: (not e.protected, e.name.casefold())
            )
            names = [_named(e, detail) for e in ordered]
            totals[consequence] = totals.get(consequence, 0) + len(names)
            rendered.append(
                {
                    "consequence": consequence,
                    "kind": kind,
                    "detail": detail,
                    "names": names,
                }
            )
        items.append(
            {
                "item": f"{target.logical_item_type}/{target.logical_item_name}"
                if target.logical_item_type
                else None,
                "target": target.item_name,
                "groups": rendered,
            }
        )
    notes = list(policy)
    if runtime:
        notes.append(
            f"Weaver also installs {runtime} generated load and test "
            f"{'artefact' if runtime == 1 else 'artefacts'}."
        )
    if left_out:
        notes.append(
            f"{left_out} {'object' if left_out == 1 else 'objects'} "
            "left out (unchanged or not selected)."
        )
    next_action = None
    if not no_op:
        next_action = "Run weaver build without --dry-run to apply this plan"
        if any(effect.needs_load for effect in effects):
            next_action += ", then weaver load to refill what it empties"
        next_action += "."
    return {
        "command": "Build",
        "workspace": workspace,
        "items": items,
        "empty": "No changes." if no_op else "No changes to the project's objects.",
        "totals": totals,
        "notes": notes,
        "next": next_action,
    }


def _named(effect: PlannedEffect, detail: str | None) -> str:
    """An effect's name with its marks: Prohibit rebuild, and why it was reached."""

    marks = []
    if effect.protected and detail not in (PROHIBIT_REBUILD, MIRROR_COPY):
        marks.append(PROHIBIT_REBUILD)
    if effect.reason:
        marks.append(effect.reason)
    return f"{effect.name} ({'; '.join(marks)})" if marks else effect.name


def policy_notes(directives) -> list[str]:
    """One line for each build policy entry: applied before, or what it does now."""

    from .policy import FLAGS

    lines = []
    for directive in directives.directives:
        if directive.policy is None:
            continue
        entry = (
            f"Build policy {directive.policy}: {directive.kind} '{directive.pattern}'"
        )
        if not directive.pending:
            when = (
                directive.applied.strftime("%Y-%m-%d %H:%M UTC")
                if directive.applied is not None
                else "an earlier Build"
            )
            lines.append(f"{entry} already applied on {when}; nothing to do.")
            continue
        names = ", ".join(
            identity.object_id.qualified
            if getattr(identity, "object_id", None) is not None
            else str(identity)
            for identity in directive.objects
        )
        action = "rebuilds" if directive.kind == "rebuild" else "stops impact at"
        lines.append(
            f"{entry} {action} {names}; recorded as applied once its work "
            f"succeeds. ({FLAGS[directive.kind]} has the same effect and is not recorded.)"
        )
    return lines


def _schema(identity) -> str | None:
    object_id = getattr(identity, "object_id", None)
    return getattr(identity, "schema", None) if object_id is None else object_id.schema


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


def preview_build(bundle, *, repository, bindings, state) -> BuildPreview:
    """The dry run of a just-generated ``bundle``: its plan, objects and effects."""

    from ..catalogue.builtin import BUILTIN_ITEM
    from ..etl import runtime_artefacts
    from .planner import certifiable_identities

    plan = bundle.plan
    envelope = thaw_value(plan.build_envelope)
    assert isinstance(envelope, dict)
    selection = envelope["selection"]
    from .incremental import BuildSelection

    decided = BuildSelection.from_mapping(selection)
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
            "held",
            set(selection["impact"].get("held", ())),
            "A no-impact instruction keeps it; impact stops here",
        ),
        (
            "requested",
            set(selection["impact"].get("requested", ())),
            "Named to rebuild though unchanged",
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
                    "cause": decided.cause(logical),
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
    # Only what the project authored counts as left out: never the catalogue
    # item's tables, nor what Weaver keeps under ``_`` in every item.
    generated = {str(artefact.identity) for artefact in runtime_artefacts(repository)}
    authored = {
        identity
        for identity, logical in candidates.items()
        if logical.item != BUILTIN_ITEM
        and identity not in generated
        and _schema(logical) != ETL_SCHEMA
    }
    left_out = sum(
        1
        for obj in objects
        if obj["identity"] in authored
        and obj["classification"] == "unchanged"
        and not obj["selected_for_build"]
        and not obj["selected_for_drop"]
    ) + sum(
        1
        for node in envelope.get("omitted_nodes", ())
        if not node["node_id"].startswith(f"{BUILTIN_ITEM}/")
    )
    return BuildPreview(
        plan, tuple(objects), effects=tuple(bundle.effects), left_out=left_out
    )
