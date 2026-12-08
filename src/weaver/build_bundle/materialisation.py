"""Plan the copy that brings a borrowed object's contents into its own item."""

from __future__ import annotations

import json

from ..catalogue.builtin import standard_surface_references
from ..catalogue.tables import (
    CATALOGUE_SCHEMA,
    KEY_DICTIONARY,
    RECONCILE_KEYS_PROCEDURE,
)
from ..declaration.metadata import ObjectId
from ..declaration.model import (
    LAKEHOUSE,
    PROCEDURE_SHAPE,
    WAREHOUSE,
    WeaverDocumentId,
)
from .changes import added
from .dependencies import dropped_key, object_key
from .documents import document_requirements
from .models import BuildBatch, InstallAction
from .payloads import sha256_hex
from .stages import BUILD, PlannedStage

MATERIALISE_MIRROR = "materialise_mirror"


def materialisable(repository, registered, selected, mirrored) -> set:
    """The selected borrowed Tables and Folders a copy can bring in.

    A mirror is what its Registry row, copied from the source workspace, says
    it is, as production's would; with no row, what its document declares.
    :func:`~weaver.build_bundle.selection.outcome` decides which are copied
    in: what production would keep (R4).
    """

    def kind(identity):
        if identity in registered:
            return registered[identity].object_type
        source = repository.source_documents.get(identity)
        return source and source.kind.lower()

    return {
        identity
        for identity in selected
        if identity in mirrored
        and identity.item.item_type in (LAKEHOUSE, WAREHOUSE)
        and kind(identity) in ("table", "folder")
    }


def _key_requirements(item) -> tuple[str, ...]:
    """What a Warehouse copy's call to ``_.[Reconcile keys]`` uses.

    A mirror of a source built before the procedure existed has neither it nor
    the dictionary view until this Build deploys them.
    """

    if item.item_type != WAREHOUSE:
        return ()
    procedure = WeaverDocumentId(
        item,
        ObjectId(CATALOGUE_SCHEMA, RECONCILE_KEYS_PROCEDURE),
        shape=PROCEDURE_SHAPE,
    )
    keys = [object_key(procedure)]
    for pair in standard_surface_references(item)[1]:
        if pair.destination.object_id.object == KEY_DICTIONARY.name:
            keys.extend((object_key(pair.destination), object_key(pair.source)))
    return tuple(keys)


def materialisation_stage(repository, protected, *, item, target, clustering=None):
    """One action per mirror the Build copies in.

    ``clustering`` maps a Table to the columns ``_.KeyDictionary`` says it is
    clustered by. A Warehouse copy is created clustered so, and the key
    reconciliation that follows it then finds nothing to change. A Lakehouse
    copy takes its source's clustering with its source's definition. The
    document's own ``Cluster by`` applies at the copy's next load.
    """

    actions, payloads, changes, provides, requires = [], {}, [], {}, {}
    for identity, mirror in sorted(protected.items(), key=lambda pair: str(pair[0])):
        if identity.item != item:
            continue
        kind = "folder" if identity.is_files else "table"
        slug = str(identity).replace("/", "--")
        filename = slug + ".materialise-mirror.json"
        cluster_by = (
            list((clustering or {}).get(identity) or ())
            if kind == "table" and item.item_type == WAREHOUSE
            else []
        )
        content = json.dumps(
            {
                "identity": str(identity),
                "physical_type": kind,
                **({"cluster_by": cluster_by} if cluster_by else {}),
                "area": "Files" if identity.is_files else "Tables",
                "schema": identity.object_id.schema,
                "name": identity.object_id.object,
                "source_workspace": mirror.source_workspace,
                "source_target": mirror.source_target,
                "source_schema": mirror.source_schema,
                "source_object": mirror.source_object,
            },
            sort_keys=True,
        ).encode()
        action = InstallAction(
            id="materialise-" + slug,
            kind=MATERIALISE_MIRROR,
            resource_node_id=str(identity),
            executor=MATERIALISE_MIRROR,
            payload=filename,
            payload_sha256=sha256_hex(content),
        )
        actions.append(action)
        payloads[filename] = content
        changes.append(added(kind, identity.object_id.qualified, action.id))
        provides[action.id] = (object_key(identity), dropped_key(identity))
        requires[action.id] = tuple(
            key
            for key in document_requirements(repository, identity, target_id=target.id)
            if key != dropped_key(identity)
        ) + (_key_requirements(item) if kind == "table" else ())
    if not actions:
        return None
    return PlannedStage(
        phase=BUILD,
        slug="materialise-protected-mirrors",
        description=f"Materialising {item.item_type}/{target.item_name} from {item.item_type}/{mirror.source_target}",
        batches=(
            BuildBatch(
                id="materialise-" + str(item).replace("/", "--"),
                target_id=target.id,
                actions=tuple(actions),
            ),
        ),
        payloads=payloads,
        changes={target.id: tuple(changes)},
        provides=provides,
        requires=requires,
    )


def materialisation_stages(repository, protected, *, item, target, clustering=None):
    groups = {}
    for identity, mirror in protected.items():
        if identity.item == item:
            groups.setdefault((mirror.source_workspace, mirror.source_target), {})[
                identity
            ] = mirror
    return tuple(
        materialisation_stage(
            repository, group, item=item, target=target, clustering=clustering
        )
        for _key, group in sorted(groups.items(), key=lambda pair: str(pair[0]))
    )
