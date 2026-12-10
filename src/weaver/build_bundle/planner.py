"""Plan an item-oriented repository as a build bundle.

Item dependency layers and stages order the presentation. Execution order is the
physical DAG compiled from each action's dependency keys, so independent items
and branches overlap.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Mapping

from ..catalogue.claims import without_claims
from ..catalogue.state import Catalogue
from ..catalogue.tables import ROLE_SHORTCUT
from ..declaration.model import (
    LAKEHOUSE,
    SEMANTIC_MODEL,
    WAREHOUSE,
    WeaverDocumentId,
    WeaverItemId,
    WeaverRepository,
)
from ..errors import BuildError
from ..etl import item_runtime_artefacts, load_schemas, runtime_artefacts
from ..locations import Location
from ..store import Store
from .bundle import (
    BuildBundle,
    compute_bundle_id,
    write_bundle,
)
from .catalogue_actions import (
    collect_claims,
    planned_publication,
    publication_facts,
    render_catalogue_after_build,
    render_catalogue_before_build,
    render_mirror_deregistration,
)
from .dependencies import (
    DECERTIFIED,
    PHYSICAL_COMPLETE,
    PREPARED,
    UPGRADED,
    catalogue_step_key,
)
from .documents import lakehouse_build_stages, warehouse_build_stages
from .drops import lakehouse_drop_stages, warehouse_drop_stages
from .effects import (
    CONTENT_KEPT,
    MIRROR_COPY,
    MODEL_DATA,
    REBUILT,
    REMOVED,
    REPLACED_BY_SHORTCUT,
    SOURCE_KEPT,
    PlannedEffect,
    pointer_replaced,
)
from .endpoints import lakehouse_endpoint_refresh_stage, narrow_endpoint_refreshes
from .execution import BundleExecution, ExecutionIdentity, select_spark_home
from .executors.sql_endpoint_refresh import (
    AWAIT_EXECUTOR,
    START_EXECUTOR,
    START_TABLES_EXECUTOR,
)
from .executors.sql_endpoint_refresh import CONTRACTS as ENDPOINT_REFRESH_CONTRACTS
from .models import OMIT_TARGET_UNBOUND, OmittedNode
from .prune import TargetInventory, lakehouse_prune_stage, warehouse_prune_stage
from .runtime import item_runtime_removals, item_runtime_stages
from .runtime_tables import (
    VIEW_STATE_SLUG,
    changed_semantic_validations,
    render_runtime_state_reconciliation,
    runtime_state_establishment,
    runtime_state_invalidation,
    view_state_establishment,
)
from .schemas import lakehouse_schema_stage, warehouse_schema_stage
from .selection import (
    BuildSelection,
    installed_as_pointer,
    select_build,
    stale_through_shortcuts,
)
from .shortcuts import plan_lakehouse_shortcuts, plan_warehouse_shortcuts
from .stages import PlannedStage, enumerate_stages, merge_layer_stages
from .targets import BoundTarget, ItemBindings, WarehouseBinding


def generate_item_build_bundle(
    repository: WeaverRepository,
    *,
    bindings: ItemBindings,
    output: Location,
    store: Store,
    target_inventories: Mapping[WeaverItemId, TargetInventory] | None = None,
    catalogue: Catalogue,
    stale_claims: tuple = (),
    catalogue_binding: WarehouseBinding | None,
    execution: ExecutionIdentity | None = None,
    shortcut_sources: Mapping[str, object] | None = None,
    warn=None,
    directives=None,
) -> BuildBundle:
    """Plan a Build of ``bindings`` as a sealed bundle.

    ``directives`` are the Build's ``rebuild``, ``no_rebuild`` and
    ``no_impact`` instructions, from flags and a build selection, resolved
    against the selected items before any work. The plan freezes them.
    """

    if catalogue_binding is None:
        from .workflow import require_catalogue_for

        require_catalogue_for(bindings)
    if execution is None:
        # The bindings already name the workspace. An orchestrated build resolves
        # ids and the Environment and passes them in; planning alone knows
        # neither, and says so rather than inventing them.
        execution = ExecutionIdentity(
            workspace_name=next(
                (
                    b.workspace_name
                    for b in (catalogue_binding, *(e.target for e in bindings.entries))
                    if getattr(b, "workspace_name", None)
                ),
                "",
            )
        )
    by_item = bindings.by_item
    if not by_item:
        raise BuildError("Select at least one Weaver item to build")
    known = {item.identity for item in repository.items}
    unknown = set(by_item) - known
    if unknown:
        raise BuildError(
            "Item(s) not found in the project: " + ", ".join(sorted(map(str, unknown)))
        )

    # Documents drive prune, schema and physical build planning. Shortcut
    # destinations and runtime artefacts are selected separately for their own
    # executors. Validations are selected only for catalogue publication; their
    # compiled runtime artefacts have separate identities.
    (
        selected_documents,
        selected_shortcuts,
        selected_loads,
        selected_validations,
    ) = _selectable(repository, by_item)
    selected_ids = selected_documents | selected_shortcuts | selected_loads
    certifiable_ids = selected_ids | selected_validations

    from .targets import bind_inventory_target

    inventories = dict(target_inventories or {})
    target_by_item = {
        item: bind_inventory_target(
            by_item[item].to_bound_target(), inventories.get(item)
        )
        for item in sorted(by_item, key=str)
    }
    targets = tuple(target_by_item.values())
    for item, target in target_by_item.items():
        inventory = inventories.get(item)
        if inventory is None:
            raise BuildError(f"planning {item} requires a prepared target inventory")
        if inventory.target_id != target.id:
            raise BuildError(
                f"inventory for {item} describes {inventory.target_id}, not {target.id}"
            )

    from .legacy_signatures import upgrade_legacy_signatures
    from .reports import bind_reports

    # Plans against current signatures; the upgrade stage rewrites the rows.
    catalogue, legacy_signatures = upgrade_legacy_signatures(
        catalogue, repository, items=by_item
    )
    repository = bind_reports(repository, target_by_item, catalogue)
    registered = _registered_in(catalogue, by_item)
    selection = select_items(
        repository,
        catalogue,
        by_item=by_item,
        inventories=inventories,
        directives=directives,
    )
    selected_for_drop = set(selection.selected_for_drop)
    selected_for_build = set(selection.selected_for_build)
    removed = set(registered) - selected_ids
    # What is altered with its data kept, and whose document changed, must
    # keep its declared kind and shape.
    checked = set(selection.kept_data) & set(selection.impact.changed)
    # Those of them that start tracking changes, which their kept rows allow.
    tracking: set = set()
    if checked:
        from .in_place import (
            refuse_shape_changes,
            replaced_by_upgrade,
            reshaped,
            switched_on,
        )

        # The catalogue brings its own tables to their documents: a legacy
        # ``_.Installation`` in ``upgrade-catalogue``, a table only a Build
        # writes in its check.
        checked = {
            identity
            for identity in checked
            if not replaced_by_upgrade(identity, catalogue)
        }
        refuse_shape_changes(
            repository,
            catalogue,
            {identity for identity in checked if not reshaped(identity)},
            selection.directives,
        )
        tracking = switched_on(repository, catalogue, checked)

    if catalogue_binding is None:
        return _semantic_bundle_without_catalogue(
            repository,
            selection=selection,
            selected_for_build=selected_for_build,
            certifiable_ids=certifiable_ids,
            target_by_item=target_by_item,
            execution=execution,
            output=output,
            store=store,
        )
    catalogue_target = _catalogue_target(catalogue_binding, targets)
    if all(target.id != catalogue_target.id for target in targets):
        targets = targets + (catalogue_target,)
    from ..catalogue.builtin import BUILTIN_ITEM

    # For a shortcut producer outside this build, ``_.Installation`` supplies the
    # target. Build bindings take precedence over installed targets.
    installed_sources = installed_shortcut_sources(
        repository,
        catalogue,
        build_bindings=by_item,
        workspace_of=catalogue_target,
    )
    shortcut_target_by_item = {**installed_sources, **target_by_item}
    shortcut_target_by_item.setdefault(BUILTIN_ITEM, catalogue_target)
    # Shortcut actions refer to source targets by plan target id.
    declared_ids = {target.id for target in targets}
    targets = targets + tuple(
        source for source in installed_sources.values() if source.id not in declared_ids
    )

    from .catalogue_actions import render_catalogue_upgrade

    upgrade = render_catalogue_upgrade(
        catalogue, catalogue_target=catalogue_target, signatures=legacy_signatures
    )
    from .in_place import VERIFIED

    # Shape checks of kept tables run first: nothing, not even decertification,
    # starts until each has passed.
    stages: list[PlannedStage] = (
        [upgrade.declaring(requires=(VERIFIED,), provides=(UPGRADED, PREPARED))]
        if upgrade is not None
        else []
    )
    omitted: list[OmittedNode] = []
    # What is kept or copied in is built but never dropped or created, and
    # keeps its Bookmark.
    materialised = {
        identity: catalogue.mirrors[identity] for identity in selection.materialised
    }
    # A copy is clustered as the catalogue says its Table is, which for a
    # mirror is its source's row; its document's applies at its next load.
    copy_clustering = {
        identity: catalogue.clustering(identity) or () for identity in materialised
    }
    preserved = set(selection.kept_data)
    effects: list[PlannedEffect] = list(
        kept_effects(
            selection,
            repository=repository,
            target_by_item=target_by_item,
            inventories=inventories,
        )
    )
    if tracking:
        from .in_place import tracking_effects

        effects.extend(
            tracking_effects(repository, tracking, target_by_item=target_by_item)
        )

    # Decertify what this Build drops, including pointers refreshed in place;
    # publication inserts each row again with its date. What it keeps stays
    # certified, and its date moves here if its change goes further.
    decertified = removed | (selected_for_build - preserved)
    dated = selection.dated_before_work
    # Publication must compare against the post-deletion catalogue. Otherwise an
    # unchanged projection could compare equal and leave a rebuilt row deleted.
    deleted_claims = collect_claims(catalogue, decertified, stale_claims=stale_claims)
    catalogue_after_deletions = without_claims(catalogue, deleted_claims)

    catalogue_before = render_catalogue_before_build(
        catalogue,
        decertified,
        catalogue_target=catalogue_target,
        stale_claims=stale_claims,
        claims=deleted_claims,
        dated=dated,
    )
    if catalogue_before is not None:
        stages.append(
            catalogue_before.declaring(
                requires=(UPGRADED, VERIFIED), provides=(DECERTIFIED, PREPARED)
            )
        )

    # Runtime state is reset here, between decertification and the first
    # physical action, and never after it. See
    # :mod:`weaver.build_bundle.runtime_tables`.
    runtime_state = runtime_state_invalidation(
        repository,
        items=tuple(target_by_item),
        selected_for_build=selected_for_build,
        catalogue=catalogue,
    )

    established_state = runtime_state_establishment(
        repository,
        items=tuple(target_by_item),
        selected_for_build=selected_for_build
        | changed_semantic_validations(repository, catalogue, items=target_by_item),
        holds_table=_catalogue_holds(inventories),
        preserved_data=preserved,
    )
    reconciliation = render_runtime_state_reconciliation(
        runtime_state,
        catalogue_target=catalogue_target,
        establishment=established_state,
    )
    if reconciliation is not None:
        stages.append(
            reconciliation.declaring(
                requires=(UPGRADED, DECERTIFIED, VERIFIED), provides=(PREPARED,)
            )
        )

    view_state = view_state_establishment(
        repository,
        items=tuple(target_by_item),
        selected_for_build=selected_for_build,
    )

    for layer in _item_layers(repository, target_by_item):
        layer_stages: list[PlannedStage] = []
        for item in layer:
            planned = plan_item_build(
                repository,
                item=item,
                target=target_by_item[item],
                inventory=inventories[item],
                target_by_item=shortcut_target_by_item,
                selected_documents=selected_documents,
                selected_shortcuts=selected_shortcuts,
                shortcut_sources=shortcut_sources,
                selected_for_drop=selected_for_drop
                - selected_loads
                - selected_validations,
                selected_for_build=selected_for_build
                - selected_loads
                - selected_validations,
                selected_loads=selected_for_build & selected_loads,
                removed=removed,
                registered=registered,
                catalogue_target=catalogue_target,
                mirrored=catalogue.mirrors,
                preserved=preserved,
                materialised=materialised,
                copy_clustering=copy_clustering,
                checked=checked,
            )
            layer_stages.extend(planned.stages)
            omitted.extend(planned.omitted)
            effects.extend(planned.effects)
        stages.extend(merge_layer_stages(layer_stages))

    _refuse_selected_omissions(omitted)

    selected_models = {
        identity
        for identity in selected_for_build
        if identity.item in repository.semantic_models
    }
    # Dropped, and their change goes no further. One with no row has no date
    # to keep.
    kept_dates = {
        identity: catalogue.registered[identity].build_datetime
        for identity in selection.date_kept_on_insert
        if identity in catalogue.registered
    }
    from .clustering import clustering_effects

    effects.extend(
        clustering_effects(
            repository,
            catalogue,
            selection,
            documents=selected_documents,
            target_by_item=target_by_item,
        )
    )
    publication = planned_publication(
        repository,
        certifiable_ids,
        target_by_item,
        current=catalogue_after_deletions,
        selected_models=selected_models,
        # The objects whose mirror the deregistration stage below removes.
        materialised=set(selection.deregistered),
        kept_dates=kept_dates,
        warn=warn,
    )
    published = [
        render_runtime_state_reconciliation(
            (),
            catalogue_target=catalogue_target,
            establishment=view_state,
            slug=VIEW_STATE_SLUG,
            description="record the Views this build created",
            index=1,
        ),
        # Deregister a mirror only after physical work gives the object its own
        # rows.
        render_mirror_deregistration(
            selection.deregistered,
            catalogue_target=catalogue_target,
        ),
        *render_catalogue_after_build(
            repository,
            certifiable_ids,
            target_by_item,
            catalogue_target=catalogue_target,
            # Compare publication against the catalogue after claim deletion.
            current=catalogue_after_deletions,
            selected_models=selected_models,
            publication=publication,
        ),
    ]
    # Publication certifies only physical work that succeeded, and the Registry
    # is published last.
    previous = PHYSICAL_COMPLETE
    for index, stage in enumerate(stage for stage in published if stage is not None):
        stages.append(
            stage.declaring(requires=(previous,), provides=(catalogue_step_key(index),))
        )
        previous = catalogue_step_key(index)

    sequences, payloads, target_changes, required = enumerate_stages(
        narrow_endpoint_refreshes(stages),
        targets=targets,
        completion_target_id=catalogue_target.id,
    )
    from .in_place import refuse_data_loss

    refuse_data_loss(
        selection,
        inventories=inventories,
        target_by_item=target_by_item,
        effects=effects,
        changes=target_changes,
    )

    omitted.extend(
        OmittedNode(
            node_id=str(identity),
            reason=OMIT_TARGET_UNBOUND,
            detail=f"item {identity.item} is not bound",
        )
        for identity in sorted(repository.source_documents, key=str)
        if identity not in certifiable_ids
    )
    from ..mutation.models import MutationPlan, PhysicalScope
    from .selection import _physical_types

    table_shapes = {}
    import json

    for stage in stages:
        for batch in stage.batches:
            for action in batch.actions:
                if action.executor == "spark_table":
                    assert action.payload is not None
                    payload = json.loads(stage.payloads[action.payload])
                    table_shapes[action.id] = {
                        "schema_mode": payload["schema_mode"],
                        "declared_columns": payload["declared_columns"],
                        "query_shape_deferred": payload["source_query"] is not None,
                        "authored_setup_deferred": bool(payload["setup"]),
                    }

    plan = MutationPlan(
        targets=targets,
        sequences=sequences,
        execution=BundleExecution.of(
            execution,
            catalogue_target_id=catalogue_target.id,
            spark_home_target_id=select_spark_home(
                target_by_item.values(), needed=_needs_spark(sequences)
            ),
        ),
        build_envelope={
            "repository_name": repository.name,
            "repository_signature": repository.signature,
            "selection": selection.to_mapping(),
            "omitted_nodes": [
                node.to_mapping()
                for node in sorted(omitted, key=lambda n: (n.node_id, n.reason))
            ],
            "target_changes": {
                key: [change.to_mapping() for change in value]
                for key, value in sorted(target_changes.items())
            },
            "runtime_state": [one.to_mapping() for one in runtime_state],
            "runtime_state_established": [
                one.to_mapping() for one in (*established_state, *view_state)
            ],
            **publication_facts(
                publication, deleted_claims, kept_dates=kept_dates, dated=dated
            ),
            "observed_physical_types": {
                str(identity): physical
                for identity, physical in _physical_types(
                    repository, selected=selected_ids, inventories=inventories
                ).items()
            },
            "table_shapes": table_shapes,
        },
        protected_scopes=tuple(
            PhysicalScope(source.id, "")
            for source in installed_sources.values()
            if source.id not in {target.id for target in target_by_item.values()}
        ),
        required_completion=required,
        driver_contracts=(
            ENDPOINT_REFRESH_CONTRACTS
            if any(
                a.executor in REFRESH_EXECUTORS
                for sequence in sequences
                for batch in sequence.batches
                for a in batch.actions
            )
            else ()
        ),
    )
    plan = replace(plan, bundle_id=compute_bundle_id(plan))
    bundle = write_bundle(
        output,
        plan=plan,
        payloads=payloads,
        store=store,
    )
    return replace(
        bundle,
        effects=with_causes(effects, selection, target_by_item=target_by_item),
    )


REFRESH_EXECUTORS = frozenset({START_EXECUTOR, START_TABLES_EXECUTOR, AWAIT_EXECUTOR})


def _needs_spark(sequences) -> bool:
    """Whether any planned action has to run through a Spark session."""

    from .execution import needs_spark

    return any(
        needs_spark(action)
        for sequence in sequences
        for batch in sequence.batches
        for action in batch.actions
    )


def _catalogue_holds(inventories):
    """Return whether the catalogue target already holds a runtime table.

    Reconciliation precedes physical work, so a build creating ``_`` records its
    objects on the next build or first load.
    """

    from ..catalogue.builtin import BUILTIN_ITEM
    from ..catalogue.tables import CATALOGUE_SCHEMA

    inventory = inventories.get(BUILTIN_ITEM)
    if inventory is None:
        return lambda table: False
    return lambda table: inventory.has_object(CATALOGUE_SCHEMA, table.name, "table")


def _refuse_selected_omissions(omitted: list[OmittedNode]) -> None:
    if not omitted:
        return
    details = "; ".join(
        f"{node.node_id}: {node.detail or node.reason}"
        for node in sorted(omitted, key=lambda node: (node.node_id, node.reason))
    )
    raise BuildError(f"selected object(s) could not be materialised: {details}")


def select_items(
    repository: WeaverRepository,
    catalogue,
    *,
    by_item: Mapping,
    inventories,
    directives=None,
) -> BuildSelection:
    """Select what a Build of ``by_item`` creates, drops and rebuilds."""

    documents, shortcuts, loads, _validations = _selectable(repository, by_item)
    # Freshness may depend on an item outside this build, so read it before
    # narrowing ``registered`` to bound items.
    stale_consumers = stale_through_shortcuts(
        repository, catalogue.registered, bound_items=by_item
    )
    return select_build(
        repository,
        _registered_in(catalogue, by_item),
        selected=documents | shortcuts | loads,
        stale_consumers=stale_consumers,
        inventories=inventories,
        mirrored=catalogue.mirrors,
        directives=directives,
    )


def _registered_in(catalogue, by_item: Mapping) -> dict:
    return {
        identity: document
        for identity, document in catalogue.registered.items()
        if identity.item in by_item and document.object_role != "source"
    }


def _selectable(
    repository: WeaverRepository, by_item: Mapping
) -> tuple[set, set, set, set]:
    return (
        {
            identity
            for identity, source in repository.source_documents.items()
            if identity.item in by_item and not source.is_validation
        }
        | {
            WeaverDocumentId.parse(str(item))
            for item in repository.semantic_models
            if item in by_item
        }
        | {
            WeaverDocumentId.report_root(item)
            for item in repository.reports
            if item in by_item
        },
        {
            declaration.destination
            for declaration in repository.shortcuts
            if declaration.destination.item in by_item
        }
        | {
            shortcut.destination
            for shortcut in repository.logical_shortcuts
            if shortcut.destination.item in by_item
        },
        {
            artefact.identity
            for artefact in runtime_artefacts(repository)
            if artefact.identity.item in by_item
        },
        {
            identity
            for identity, source in repository.source_documents.items()
            if identity.item in by_item and source.is_validation
        },
    )


def certifiable_identities(repository: WeaverRepository, by_item: Mapping) -> set:
    """Return every object the bound items could certify, including unchanged ones."""

    documents, shortcuts, loads, validations = _selectable(repository, by_item)
    return documents | shortcuts | loads | validations


def installable_identities(repository: WeaverRepository, by_item: Mapping) -> set:
    """Return physical identities considered by incremental installation."""

    documents, shortcuts, artefacts, _validations = _selectable(repository, by_item)
    return documents | shortcuts | artefacts


def _item_layers(
    repository: WeaverRepository,
    target_by_item: Mapping[WeaverItemId, object],
) -> tuple[tuple[WeaverItemId, ...], ...]:
    layers = repository.item_layers
    if not layers:
        raise BuildError(
            f"repository {repository.name!r} has no item dependency layers; "
            "build order is unknown"
        )
    placed = {item for layer in layers for item in layer}
    missing = set(target_by_item) - placed
    if missing:
        raise BuildError(
            "Cannot determine build order for item(s): "
            + ", ".join(sorted(map(str, missing)))
        )
    return tuple(
        selected
        for selected in (
            tuple(item for item in layer if item in target_by_item) for layer in layers
        )
        if selected
    )


@dataclass(frozen=True)
class PlannedItem:
    """One item's ordered stages and unplannable selected nodes."""

    stages: tuple[PlannedStage, ...]
    omitted: tuple[OmittedNode, ...]
    #: Shortcut destinations represented by ``omitted``.
    uncertified: frozenset
    #: What the item's stages do to the objects a person reads about.
    effects: tuple[PlannedEffect, ...] = ()


def plan_item_build(
    repository: WeaverRepository,
    *,
    item: WeaverItemId,
    target,
    inventory: TargetInventory,
    target_by_item,
    selected_documents,
    selected_shortcuts,
    selected_for_drop,
    selected_for_build,
    registered,
    catalogue_target,
    selected_loads=(),
    removed=(),
    shortcut_sources=None,
    mirrored=(),
    preserved=(),
    materialised=None,
    copy_clustering=None,
    checked=(),
) -> PlannedItem:
    """Plan one item's ordered physical stages from a selection and inventory.

    ``preserved`` are selected for build but never dropped or created: kept
    by Prohibit rebuild, or ``materialised``, which maps each mirror the Build
    copies in to its ``_.Mirror`` row. ``copy_clustering`` maps each of those
    to the columns the catalogue says it is clustered by. ``checked`` are the
    objects altered with their data kept whose documents changed: their
    declared Table shapes are checked before any other action.
    """

    arguments = dict(
        repository=repository,
        item=item,
        target=target,
        inventory=inventory,
        target_by_item=target_by_item,
        selected_documents=selected_documents,
        selected_shortcuts=selected_shortcuts,
        selected_for_drop=selected_for_drop,
        selected_for_build=selected_for_build,
        registered=registered,
        catalogue_target=catalogue_target,
        selected_loads=selected_loads,
        removed=removed,
        shortcut_sources=shortcut_sources,
        mirrored=mirrored,
        preserved=set(preserved),
        materialised=dict(materialised or {}),
        copy_clustering=dict(copy_clustering or {}),
        checked=set(checked),
    )
    if item.item_type == SEMANTIC_MODEL:
        from .semantic import semantic_readback_stage, semantic_stage

        stages = ()
        if WeaverDocumentId.parse(str(item)) in selected_for_build:
            stages = (semantic_stage(repository, item, target),)
            if any(
                contribution.model == item
                and WeaverDocumentId.report_root(report) in selected_for_build
                for report, contribution in repository.reports.items()
            ):
                stages += (semantic_readback_stage(repository, item, target),)
        return PlannedItem(stages, (), frozenset(), deployment_effects(stages, target))
    if item.item_type == "Report":
        from .reports import report_stages

        stages = (
            report_stages(repository, item, target)
            if WeaverDocumentId.report_root(item) in selected_for_build
            else ()
        )
        return PlannedItem(stages, (), frozenset(), deployment_effects(stages, target))
    if item.item_type == LAKEHOUSE:
        return _plan_lakehouse_item(**arguments)
    if item.item_type == WAREHOUSE:
        return _plan_warehouse_item(**arguments)
    raise BuildError(f"unsupported Weaver item type {item.item_type!r}")


def _plan_lakehouse_item(**arguments) -> PlannedItem:
    target = arguments["target"]
    return _plan_item(
        **arguments,
        shortcut_planner=plan_lakehouse_shortcuts,
        prune_planner=lakehouse_prune_stage,
        drop_planner=lakehouse_drop_stages,
        schema_planner=lakehouse_schema_stage,
        build_planner=lakehouse_build_stages,
        runtime_destination=target.spark_target,
        endpoint_planner=lakehouse_endpoint_refresh_stage,
    )


def _plan_warehouse_item(**arguments) -> PlannedItem:
    return _plan_item(
        **arguments,
        shortcut_planner=plan_warehouse_shortcuts,
        prune_planner=warehouse_prune_stage,
        drop_planner=warehouse_drop_stages,
        schema_planner=warehouse_schema_stage,
        build_planner=warehouse_build_stages,
        runtime_destination=None,
        endpoint_planner=None,
    )


def _plan_item(
    repository,
    *,
    item,
    target,
    inventory,
    target_by_item,
    selected_documents,
    selected_shortcuts,
    selected_for_drop,
    selected_for_build,
    registered,
    catalogue_target,
    selected_loads,
    removed,
    shortcut_sources,
    mirrored,
    preserved,
    materialised,
    checked,
    shortcut_planner,
    prune_planner,
    drop_planner,
    schema_planner,
    build_planner,
    runtime_destination,
    endpoint_planner,
    copy_clustering=None,
) -> PlannedItem:
    from .materialisation import materialisation_stages

    selected_for_build = selected_for_build - preserved
    shortcuts = shortcut_planner(
        repository,
        item=item,
        target=target,
        target_by_item=target_by_item,
        selected=selected_for_build & selected_shortcuts,
        sources=shortcut_sources,
        catalogue_target=catalogue_target,
    )
    artefacts = item_runtime_artefacts(
        repository,
        item=item,
        destination=runtime_destination,
    )
    stages: list[PlannedStage] = []
    stages.extend(
        materialisation_stages(
            repository,
            materialised,
            item=item,
            target=target,
            clustering=copy_clustering or {},
        )
    )

    # Prune sees every declared shortcut destination, not only selected ones; an
    # unchanged shortcut remains desired state. The stage derives load artefacts.
    prune = prune_planner(
        repository,
        selected_documents,
        item=item,
        target=target,
        inventory=inventory,
        registered=registered,
    )
    if prune is not None:
        stages.append(prune)
    stages.extend(
        drop_planner(
            repository,
            selected_for_drop - _retained_pointers(selected_shortcuts, registered),
            item=item,
            target=target,
            inventory=inventory,
            registered=registered,
            reused_names=pointers_whose_name_is_reused(
                selected_for_drop,
                selected_for_build,
                selected_shortcuts,
                registered,
                mirrored,
            ),
            mirrored=mirrored,
        )
    )
    schemas = schema_planner(
        selected_documents,
        item=item,
        target=target,
        inventory=inventory,
        # Generated Warehouse load procedures require ``_``, which no document
        # declares. Deriving it from artefacts avoids creating it without procedures.
        extra_schemas=tuple(shortcuts.schemas) + load_schemas(artefacts),
    )
    if schemas is not None:
        stages.append(schemas)
    if shortcuts.stage is not None:
        stages.append(shortcuts.stage)
    stages.extend(
        build_planner(
            repository,
            selected_for_build - selected_shortcuts,
            item=item,
            target=target,
        )
    )
    from .in_place import verify_stage

    verified = verify_stage(repository, checked, item=item, target=target)
    if verified is not None:
        stages.append(verified)

    if endpoint_planner is not None:
        refresh = endpoint_planner(stages, item=item, target=target)
        if refresh is not None:
            stages.append(refresh)

    # Runtime installation follows structure and endpoint refresh. Claimed
    # artefacts are removed through their Registry rows; prune removes
    # procedures no row claims.
    stages.extend(
        item_runtime_stages(
            artefacts,
            selected_loads,
            item=item,
            target=target,
            repository=repository,
        )
    )
    stages.extend(
        item_runtime_removals(removed, item=item, target=target, registered=registered)
    )
    effects = (
        *(() if prune is None else prune.effects),
        *authored_effects(
            repository,
            item=item,
            target=target,
            inventory=inventory,
            dropped=selected_for_drop
            - _retained_pointers(selected_shortcuts, registered),
            built=selected_for_build - selected_shortcuts,
            pointed=(selected_for_build & selected_shortcuts)
            - set(shortcuts.omitted_destinations),
            registered=registered,
            mirrored=mirrored,
            materialised=materialised,
            schemas=schemas,
        ),
    )
    return PlannedItem(
        stages=tuple(stages),
        omitted=shortcuts.omitted,
        uncertified=frozenset(shortcuts.omitted_destinations)
        & frozenset(selected_for_build),
        effects=effects,
    )


#: Physical kinds that hold data of their own.
_CONTENT = frozenset({"table", "folder"})
#: An authored document's kind as the inventory names it.
_DOCUMENT_KINDS = {"Table": "table", "View": "view", "Folder": "folder"}


def authored_effects(
    repository,
    *,
    item,
    target,
    inventory,
    dropped,
    built,
    pointed,
    registered,
    mirrored,
    materialised,
    schemas,
) -> tuple[PlannedEffect, ...]:
    """What one item's Build does to each object its project declares.

    ``dropped`` are the objects a managed drop removes, ``built`` the documents
    the Build creates, ``pointed`` the shortcuts it creates or repoints, and
    ``materialised`` the mirrors it copies in. An object
    dropped and built again is one effect, decided by what it held: an owned
    table or folder loses its data, while a shortcut or borrowed view replaced
    by an owned object keeps its source and leaves the new object empty.

    The catalogue item and Weaver's runtime artefacts emit nothing.
    """

    from ..catalogue.builtin import BUILTIN_ITEM
    from ..dry_run import (
        CREATED,
        DROPPED_DATA,
        DROPPED_DEFINITION,
        MATERIALISED,
        UPDATED,
    )
    from ..etl import ETL_SCHEMA

    if item == BUILTIN_ITEM:
        return ()
    effects: list[PlannedEffect] = []
    mirrored = set(mirrored)
    declarations = {
        declaration.destination: declaration
        for declaration in repository.shortcuts
        if declaration.owner == item
    }

    def effect(consequence, kind, name, detail=None, **flags):
        effects.append(
            PlannedEffect(target.id, consequence, kind, name, detail, **flags)
        )

    def protected(identity) -> bool:
        source = repository.source_documents.get(identity)
        return source is not None and bool(source.document.prohibit_rebuild)

    def shortcut_kind(declaration) -> str:
        if declaration.is_view:
            return "view"
        if declaration.is_schema:
            return "schema_shortcut"
        return "folder_shortcut" if declaration.is_files else "table_shortcut"

    def shortcut_name(declaration) -> str:
        return (
            declaration.name
            if declaration.is_schema
            else declaration.destination.object_id.qualified
        )

    for identity in sorted((dropped | built | pointed) - set(materialised), key=str):
        object_id = getattr(identity, "object_id", None)
        if identity.item != item or (
            object_id is not None and object_id.schema == ETL_SCHEMA
        ):
            continue
        if identity in pointed:
            declaration = declarations.get(identity)
            if declaration is None or declaration.destination_identity is not None:
                continue  # A runtime reference into ``_``.
            if declaration.schema == ETL_SCHEMA:
                continue
            kind, name = shortcut_kind(declaration), shortcut_name(declaration)
        else:
            source = repository.source_documents.get(identity)
            kind = _DOCUMENT_KINDS.get(getattr(source, "kind", None))
            if kind is None:
                continue
            name = identity.object_id.qualified
        installed = inventory.physical_type(identity)
        guarded = protected(identity)
        if identity not in dropped:
            if installed is None:
                effect(CREATED, kind, name)
            else:
                effect(UPDATED, kind, name, CONTENT_KEPT if kind in _CONTENT else None)
            continue
        # Dropped first: what it held decides what is lost.
        pointer = installed_as_pointer(registered, mirrored, identity)
        if identity in pointed:
            if pointer or installed not in _CONTENT:
                effect(UPDATED, kind, name)
            else:
                effect(
                    DROPPED_DATA,
                    installed,
                    name,
                    REPLACED_BY_SHORTCUT,
                    protected=guarded,
                )
        elif identity in built:
            if pointer and kind in _CONTENT:
                detail = pointer_replaced(kind, warehouse=target.kind == "warehouse")
                effect(UPDATED, kind, name, detail, needs_load=True)
            elif installed == kind and kind in _CONTENT:
                effect(
                    DROPPED_DATA,
                    kind,
                    name,
                    REBUILT,
                    protected=guarded,
                    needs_load=True,
                )
            elif installed == kind or pointer:
                effect(UPDATED, kind, name)
            else:
                # Its kind changes: the old object goes and a new one is made.
                if installed in _CONTENT:
                    effect(DROPPED_DATA, installed, name, REMOVED, protected=guarded)
                else:
                    effect(DROPPED_DEFINITION, installed, name)
                effect(CREATED, kind, name)
        elif pointer:
            effect(DROPPED_DEFINITION, f"{installed}_shortcut", name, SOURCE_KEPT)
        elif installed in _CONTENT:
            effect(DROPPED_DATA, installed, name, REMOVED, protected=guarded)
        else:
            effect(DROPPED_DEFINITION, installed, name)
    for identity in sorted(materialised, key=str):
        if identity.item == item:
            effect(
                MATERIALISED,
                "folder" if identity.is_files else "table",
                identity.object_id.qualified,
                MIRROR_COPY,
                protected=True,
            )
    if schemas is not None:
        for change in schemas.changes.get(target.id, ()):
            if change.name.casefold() not in (ETL_SCHEMA, "dbo"):
                effect(CREATED, "schema", change.name)
    return tuple(effects)


def deployment_effects(stages, target) -> tuple[PlannedEffect, ...]:
    """A Power BI item whose definition the Build deploys."""

    from ..dry_run import UPDATED

    kinds = {
        action.kind
        for stage in stages
        for batch in stage.batches
        for action in batch.actions
    }
    if "semantic_model" in kinds:
        return (
            PlannedEffect(
                target.id, UPDATED, "semantic_model", target.item_name, MODEL_DATA
            ),
        )
    if "report_definition" in kinds:
        return (PlannedEffect(target.id, UPDATED, "report", target.item_name),)
    return ()


def kept_effects(
    selection, *, repository, target_by_item, inventories
) -> tuple[PlannedEffect, ...]:
    """The objects a Build alters with their data kept, without dropping them.

    Prohibit rebuild, or ``no_rebuild`` for this Build, keeps an object's data
    and sets it to load. The catalogue item's tables emit nothing.
    """

    from ..catalogue.builtin import BUILTIN_ITEM
    from ..dry_run import KEPT, PROHIBIT_REBUILD
    from .directives import NO_REBUILD
    from .selection import prohibits_rebuild

    effects = []
    for identity in selection.kept:
        target = target_by_item.get(identity.item)
        if target is None or identity.item == BUILTIN_ITEM:
            continue
        # Kept by the property, or else by the directive.
        protected = prohibits_rebuild(repository, identity)
        named = selection.directives.label(identity, NO_REBUILD)
        effects.append(
            PlannedEffect(
                target.id,
                KEPT,
                # Installed as a Table or Folder: what it keeps is its data.
                inventories[identity.item].physical_type(identity),
                identity.object_id.qualified,
                PROHIBIT_REBUILD if protected else f"{CONTENT_KEPT}, named in {named}",
                protected=protected,
                reason=selection.cause(identity),
            )
        )
    return tuple(effects)


def with_causes(effects, selection, *, target_by_item) -> tuple[PlannedEffect, ...]:
    """``effects`` with each one's cause, where the selection gave one.

    An effect names its object as a person reads it; this finds the object
    again by target, area and name to ask the selection why.
    """

    from dataclasses import replace as replaced

    by_name = {}
    for identity in (
        *selection.impact.impacted,
        *selection.impact.set_aside,
        *selection.impact.new,
    ):
        target = target_by_item.get(identity.item)
        object_id = getattr(identity, "object_id", None)
        if target is None or object_id is None:
            continue
        files = bool(getattr(identity, "is_files", False))
        by_name[(target.id, files, object_id.qualified.casefold())] = identity
    found = []
    for effect in effects:
        files = effect.kind in ("folder", "folder_shortcut")
        identity = by_name.get((effect.target_id, files, effect.name.casefold()))
        if effect.reason is None and identity is not None:
            effect = replaced(effect, reason=selection.cause(identity))
        found.append(effect)
    return tuple(found)


def pointers_whose_name_is_reused(
    selected_for_drop,
    selected_for_build,
    selected_shortcuts,
    registered: Mapping,
    mirrored=(),
):
    """Return dropped pointers whose names this plan reuses for owned objects.

    OneLake may reserve a shortcut's name after Fabric stops listing it. Pointer
    replacements stay in place and do not need this wait.
    """

    mirrored = set(mirrored)
    return {
        identity
        for identity in selected_for_drop
        if identity in selected_for_build
        and identity not in selected_shortcuts
        and installed_as_pointer(registered, mirrored, identity)
    }


def _retained_pointers(selected_shortcuts, registered: Mapping) -> set:
    """Return shortcut destinations that managed drop must leave in place.

    Existing pointers are overwritten in place. A destination certified under a
    different role is dropped for the kind change. Without a Registry row, the
    existing object is not Weaver's to remove.
    """

    retained = set()
    for identity in selected_shortcuts:
        document = registered.get(identity)
        if document is None or document.object_role == ROLE_SHORTCUT:
            retained.add(identity)
    return retained


def installed_shortcut_sources(
    repository: WeaverRepository,
    catalogue: Catalogue,
    *,
    build_bindings: Mapping[WeaverItemId, object],
    workspace_of: BoundTarget,
) -> dict[WeaverItemId, BoundTarget]:
    """Where a logical shortcut's source already lives, for items outside this build.

    A build binding wins; otherwise ``_.Installation`` says where the item is.
    An installed-only target is referenceable and is not a writable build
    target. Only the items a selected logical shortcut names are resolved.
    """

    from ..installed import installed_targets

    wanted = {
        shortcut.source.item
        for shortcut in repository.logical_shortcuts
        if shortcut.destination.item in build_bindings
        and shortcut.source.item not in build_bindings
    }
    if not wanted:
        return {}
    found = {}
    for item, reference in installed_targets(catalogue).items():
        if item not in wanted:
            continue
        found[item] = BoundTarget(
            id=f"{reference.kind}-{reference.name}",
            kind=reference.kind,
            item_id=reference.name,
            item_name=reference.name,
            workspace_id=workspace_of.workspace_id,
            workspace_name=workspace_of.workspace_name,
            logical_item_type=item.item_type,
            logical_item_name=item.item_name,
        )
    return found


def _semantic_bundle_without_catalogue(
    repository,
    *,
    selection,
    selected_for_build,
    certifiable_ids,
    target_by_item,
    execution,
    output,
    store,
):
    """Deploy and read back semantic models in a workspace with no catalogue.

    Nothing is installed or certified, so each selected model deploys and its
    readback verifies the definition on the model itself.
    """

    from ..mutation.models import MutationPlan
    from .semantic import semantic_readback_stage, semantic_stage

    stages: list[PlannedStage] = []
    effects: list[PlannedEffect] = []
    for item, target in target_by_item.items():
        if item.item_type == "Report":
            from .reports import report_stages

            if WeaverDocumentId.report_root(item) in selected_for_build:
                deployed = report_stages(repository, item, target)
                stages.extend(deployed)
                effects.extend(deployment_effects(deployed, target))
        elif WeaverDocumentId.parse(str(item)) in selected_for_build:
            deployed = (
                semantic_stage(repository, item, target),
                semantic_readback_stage(repository, item, target),
            )
            stages.extend(deployed)
            effects.extend(deployment_effects(deployed, target))
    targets = tuple(target_by_item.values())
    sequences, payloads, target_changes, required = enumerate_stages(
        stages, targets=targets, completion_target_id=targets[0].id
    )
    omitted = [
        OmittedNode(
            node_id=str(identity),
            reason=OMIT_TARGET_UNBOUND,
            detail=f"item {identity.item} is not bound",
        )
        for identity in sorted(repository.source_documents, key=str)
        if identity not in certifiable_ids
    ]
    plan = MutationPlan(
        targets=targets,
        sequences=sequences,
        execution=BundleExecution.of(
            execution, catalogue_target_id=None, spark_home_target_id=None
        ),
        build_envelope={
            "repository_name": repository.name,
            "repository_signature": repository.signature,
            "selection": selection.to_mapping(),
            "omitted_nodes": [
                node.to_mapping()
                for node in sorted(omitted, key=lambda n: (n.node_id, n.reason))
            ],
            "target_changes": {
                key: [change.to_mapping() for change in value]
                for key, value in sorted(target_changes.items())
            },
            "runtime_state": [],
            "runtime_state_established": [],
        },
        required_completion=required,
    )
    plan = replace(plan, bundle_id=compute_bundle_id(plan))
    bundle = write_bundle(output, plan=plan, payloads=payloads, store=store)
    return replace(bundle, effects=tuple(effects))


def _catalogue_target(binding: WarehouseBinding, targets):
    physical = binding.to_bound_target()
    matching = tuple(
        target
        for target in targets
        if target.kind == physical.kind
        and target.name == physical.name
        and (binding.item_id is None or target.item_id == physical.item_id)
    )
    for target in matching:
        if target.logical_item_name == "_weaver":
            return target
    if matching:
        return matching[0]
    return replace(physical, id=f"control-{physical.id}")
