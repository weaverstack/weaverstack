"""Render authored documents and arrange their dependency layers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from ..catalogue.builtin import BUILTIN_ITEM
from ..declaration.metadata import FOLDER, PYTHON, TABLE, VIEW
from ..declaration.model import WeaverDocumentId, WeaverItemId
from .changes import FOLDER as FOLDER_KIND
from .changes import TABLE as TABLE_KIND
from .changes import VIEW as VIEW_KIND
from .changes import added
from .dependencies import dropped_key, object_key, schema_key
from .models import (
    BUILD_FOLDER,
    BUILD_TABLE,
    BUILD_VIEW,
    BuildBatch,
    InstallAction,
)
from .payloads import sha256_hex
from .stages import BUILD, PlannedStage

_OBJECT_KIND = {TABLE: BUILD_TABLE, VIEW: BUILD_VIEW}
_CHANGE_KIND = {FOLDER: FOLDER_KIND, TABLE: TABLE_KIND, VIEW: VIEW_KIND}


def _slug(value) -> str:
    return str(value).replace("/", "--").replace(" ", "-").replace(":", "-")


@dataclass(frozen=True)
class RenderedAction:
    action: InstallAction
    payloads: Mapping[str, bytes]


def render_document_build_action(identity, source, *, destination) -> RenderedAction:
    action_slug = _slug(identity)
    if source.kind == FOLDER:
        return RenderedAction(
            action=InstallAction(
                id=f"folder-{action_slug}",
                kind=BUILD_FOLDER,
                resource_node_id=str(identity),
                executor="folder",
                payload=None,
                payload_sha256=None,
                source_path=getattr(source, "relative_path", None),
            ),
            payloads={},
        )
    ddl = source.create_ddl(destination=destination)
    filename = f"{action_slug}{ddl.extension}"
    content = ddl.content.encode("utf-8")
    return RenderedAction(
        action=InstallAction(
            id=f"object-{action_slug}",
            kind=_OBJECT_KIND[source.kind],
            resource_node_id=str(identity),
            executor=ddl.executor,
            payload=filename,
            payload_sha256=sha256_hex(content),
            source_path=getattr(source, "relative_path", None),
        ),
        payloads={filename: content},
    )


def render_lakehouse_document_build_action(
    identity, source, *, target
) -> RenderedAction:
    return render_document_build_action(
        identity, source, destination=target.spark_target
    )


def render_warehouse_document_build_action(
    identity, source, *, target
) -> RenderedAction:
    return render_document_build_action(identity, source, destination=None)


def lakehouse_build_stages(
    repository, selected_for_build, *, item: WeaverItemId, target
) -> tuple[PlannedStage, ...]:
    return _item_build_stages(
        repository,
        selected_for_build,
        item=item,
        target=target,
        renderer=render_lakehouse_document_build_action,
    )


def warehouse_build_stages(
    repository, selected_for_build, *, item: WeaverItemId, target
) -> tuple[PlannedStage, ...]:
    return _item_build_stages(
        repository,
        selected_for_build,
        item=item,
        target=target,
        renderer=render_warehouse_document_build_action,
    )


def _item_build_stages(
    repository,
    selected_for_build,
    *,
    item: WeaverItemId,
    target,
    renderer,
) -> tuple[PlannedStage, ...]:
    selected = {identity for identity in selected_for_build if identity.item == item}
    if not selected:
        return ()
    graph = repository.dependency_graph.subgraph({str(value) for value in selected})
    identities = {str(identity): identity for identity in selected}
    stages = []
    for index, layer in enumerate(graph.layers()):
        payloads: dict[str, bytes] = {}
        actions = []
        changes = []
        provides = {}
        requires = {}
        for node in sorted(layer):
            identity = identities[node]
            source = repository.source_documents[identity]
            rendered = renderer(identity, source, target=target)
            payloads.update(rendered.payloads)
            actions.append(rendered.action)
            provides[rendered.action.id] = (object_key(identity),)
            requires[rendered.action.id] = document_requirements(
                repository, identity, target_id=target.id
            )
            changes.append(
                added(
                    _CHANGE_KIND[source.kind],
                    identity.object_id.qualified,
                    rendered.action.id,
                )
            )
        stages.append(
            PlannedStage(
                phase=BUILD,
                index=index,
                slug="build-objects",
                description="build dependency layer",
                payloads=payloads,
                changes={target.id: tuple(changes)},
                batches=(
                    BuildBatch(
                        id=f"{_slug(item)}",
                        target_id=target.id,
                        actions=tuple(actions),
                    ),
                ),
                provides=provides,
                requires=requires,
            )
        )
    return tuple(stages)


def document_requirements(repository, identity, *, target_id) -> tuple[str, ...]:
    """What must exist before ``identity`` is created in its target.

    Its upstream objects, including shortcut destinations, the unmanaged
    shortcuts its query names, its schema, and the release of its own name when
    it is dropped for rebuild.
    """

    keys = [
        object_key(upstream)
        for upstream in repository.dependency_graph.upstream_of(str(identity))
    ]
    keys.extend(_unmanaged_shortcut_requirements(repository, identity))
    if not identity.is_files:
        keys.append(schema_key(target_id, identity.object_id.schema))
    keys.append(dropped_key(identity))
    return tuple(dict.fromkeys(keys))


def _unmanaged_shortcut_requirements(repository, identity) -> list[str]:
    """The item's shortcuts a SQL document names that have no managed producer.

    Creating a SQL object resolves every name in its query: a Warehouse Table's
    build script runs the query for its shape, and a View is created over it. A
    ``Dependencies`` declaration replaces discovery, and it can name neither a
    physical shortcut nor the ``_`` surface, so those are required by name. Where
    the catalogue shares the item's Warehouse, ``[_].[Bookmark]`` is the
    catalogue table itself, which a Build can be creating.
    """

    source = repository.source_documents.get(identity)
    if source is None or source.language == PYTHON:
        return []
    named = {
        WeaverDocumentId(identity.item, reference.object_id)
        for reference in source.discovered_references
        if reference.object_id is not None
    }
    if not named:
        return []
    logical = {pair.destination: pair.source for pair in repository.logical_shortcuts}
    keys = []
    for declaration in repository.shortcuts:
        destination = declaration.destination
        if declaration.owner != identity.item or destination not in named:
            continue
        if not declaration.is_logical:
            keys.append(object_key(destination))
        elif logical[destination].item == BUILTIN_ITEM:
            keys.extend((object_key(destination), object_key(logical[destination])))
    return keys
