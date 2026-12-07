"""Deploy ``Cluster by``, a Table's one property, to a table as it stands.

A property is a header that changes no row and no query result, and that the
engine applies to an existing table. ``Cluster by`` is the only one, and this
module is written for it alone: descriptions, notes and every other header
stay part of the document a signature covers.

The header is outside every signature (:func:`weaver.declaration.source.signed_hash`),
so a document that differs only in it is not a changed document, and Build
selection never sees it. What is installed is one value,
``_.TableDictionary.[Cluster by]``. Planning compares the document with that
value, from catalogue rows already in memory, and reads nothing from the
table:

- A Table this Build creates is created clustered, and publication records it.
- An installed Table whose recorded clustering differs gets one
  ``cluster_table`` action, and one catalogue write that follows it and moves
  the record. The record stays where it is until then, so a failed or
  uncertain action is planned again by the next Build.
- A borrowed mirror holds no data, so nothing is planned for it.

The actions stand outside the physical gate: clustering certifies nothing, so
its failure withholds no other object's certification.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Mapping

from ..catalogue.render import column_set
from ..catalogue.tables import TABLE_DICTIONARY
from ..declaration.metadata import TABLE
from ..declaration.model import LAKEHOUSE, WAREHOUSE, WeaverDocumentId
from ..dry_run import UPDATED
from .dependencies import PREPARED, action_key
from .documents import _slug
from .effects import CONTENT_KEPT, PlannedEffect
from .in_place import CLUSTER_TABLE
from .models import PUBLISH_CATALOGUE, BuildBatch, InstallAction
from .payloads import sha256_hex
from .stages import PROPERTY, PlannedStage

COLUMN = "cluster_by"
CLUSTER_SLUG = "cluster-in-place"
RECORD_SLUG = "record-clustering"


@dataclass(frozen=True)
class ClusteringPlan:
    """What a Build does about clustering, decided before any action is rendered.

    ``in_place`` maps each installed Table the Build clusters as it stands to
    the columns its document declares. ``recorded`` are the Tables whose
    ``Cluster by`` record this Build's publication leaves as the catalogue
    holds it: those, and each borrowed mirror whose record differs.
    """

    in_place: Mapping[WeaverDocumentId, tuple[str, ...]] = field(default_factory=dict)
    recorded: frozenset = frozenset()

    def __bool__(self) -> bool:
        return bool(self.in_place)

    def to_mapping(self) -> dict:
        return {
            "in_place": {
                str(identity): list(columns)
                for identity, columns in sorted(
                    self.in_place.items(), key=lambda pair: str(pair[0])
                )
            },
            "recorded": sorted(str(identity) for identity in self.recorded),
        }


def _dictionary_row(catalogue, identity):
    from ..catalogue.claims import catalogue_columns

    schema, name = catalogue_columns(identity)
    return next(
        (
            row
            for row in catalogue.rows.get(identity.item, {}).get(
                TABLE_DICTIONARY.name, ()
            )
            if row.get("schema_name") == schema and row.get("object_name") == name
        ),
        None,
    )


def recorded_clustering(catalogue, identity) -> str | None:
    """What the catalogue records ``identity`` as clustered by; null is none."""

    row = _dictionary_row(catalogue, identity)
    return (None if row is None else row.get(COLUMN)) or None


def plan_clustering(repository, catalogue, selection, *, documents) -> ClusteringPlan:
    """Compare each installed Table's document with its recorded clustering.

    ``documents`` are the selected items' documents. A Table the Build
    creates, by building it new, rebuilding it or copying a mirror in, is
    left to its create action and to publication.
    """

    created = set(selection.selected_for_build) - set(selection.kept)
    borrowed = set(catalogue.mirrors) - set(selection.deregistered)
    in_place = {}
    recorded = set()
    for identity in sorted(documents, key=str):
        source = repository.source_documents.get(identity)
        if (
            getattr(source, "kind", None) != TABLE
            or identity.item.item_type not in (LAKEHOUSE, WAREHOUSE)
            or identity not in catalogue.registered
            or identity in created
        ):
            continue
        if column_set(source.document.cluster_by) == recorded_clustering(
            catalogue, identity
        ):
            continue
        recorded.add(identity)
        if identity not in borrowed:
            in_place[identity] = tuple(source.document.cluster_by)
    return ClusteringPlan(in_place=in_place, recorded=frozenset(recorded))


def with_recorded_clustering(desired, current, recorded):
    """``desired`` with each of ``recorded``'s clustering as ``current`` holds it.

    Publication writes what differs from the catalogue. The record of a Table
    this Build clusters in place moves only once its action has succeeded,
    which its own catalogue write does.
    """

    from types import MappingProxyType

    from ..catalogue.state import Catalogue

    if not recorded:
        return desired
    held = {
        identity: recorded_clustering(current, identity)
        for identity in recorded
        if current is not None
    }
    rows = {item: dict(tables) for item, tables in desired.rows.items()}
    for identity, value in held.items():
        tables = rows.get(identity.item)
        row = _dictionary_row(desired, identity)
        if tables is None or row is None:
            continue
        tables[TABLE_DICTIONARY.name] = tuple(
            {**each, COLUMN: value} if each is row else each
            for each in tables[TABLE_DICTIONARY.name]
        )
    return Catalogue(
        rows=MappingProxyType(
            {item: MappingProxyType(tables) for item, tables in rows.items()}
        )
    )


def cluster_stages(
    repository, plan: ClusteringPlan, *, target_by_item, catalogue_target, after=None
) -> tuple[PlannedStage, ...]:
    """One ``cluster_table`` action per Table, and the write that records it.

    Each action waits for the plan's preparation and settles after ``after``,
    the last catalogue publication step, so it runs once the Build's other
    work is certified and beside nothing that reads or alters its table. A
    Lakehouse Table is altered and optimised
    (:func:`~weaver.build_bundle.executors.spark_table.deploy_delta_clustering`);
    a Warehouse table is copied, swapped and waited for in OneLake
    (:mod:`~weaver.build_bundle.executors.cluster_warehouse`). Both compare
    the physical table first.

    Each record needs its own action's success and settles after the record
    before it, because a Warehouse can refuse two writers of one table.
    """

    if not plan:
        return ()
    follows = () if after is None else (after,)
    by_target: dict = {}
    payloads, requires, settles = {}, {}, {}
    records, record_payloads, record_requires, record_follows = [], {}, {}, {}
    previous = None
    for identity, columns in sorted(plan.in_place.items(), key=lambda p: str(p[0])):
        target = target_by_item[identity.item]
        source = repository.source_documents[identity]
        slug = _slug(identity)
        if target.kind == "warehouse":
            from .in_place import warehouse_cluster_instruction

            instruction = warehouse_cluster_instruction(source.document)
            executor, filename = (
                "cluster_warehouse_table",
                f"cluster-{slug}.cluster-table.json",
            )
        else:
            ddl = source.create_ddl(destination=target.spark_target)
            created = json.loads(ddl.content)
            instruction = {"object": created["object"], "cluster_by": created[COLUMN]}
            executor, filename = ddl.executor, f"cluster-{slug}{ddl.extension}"
        content = (json.dumps(instruction, indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        )
        action = InstallAction(
            id=f"cluster-{slug}",
            kind=CLUSTER_TABLE,
            resource_node_id=str(identity),
            executor=executor,
            payload=filename,
            payload_sha256=sha256_hex(content),
            source_path=getattr(source, "relative_path", None),
        )
        by_target.setdefault(target.id, []).append(action)
        payloads[filename] = content
        requires[action.id] = (PREPARED,)
        settles[action.id] = follows

        statement = record_statement(identity, columns)
        record_content = (
            json.dumps([statement], indent=2, ensure_ascii=False) + "\n"
        ).encode("utf-8")
        record_filename = f"record-{slug}.tsql-batch.json"
        record = InstallAction(
            id=f"record-clustering-{slug}",
            kind=PUBLISH_CATALOGUE,
            resource_node_id=str(identity),
            executor="tsql_batch",
            payload=record_filename,
            payload_sha256=sha256_hex(record_content),
        )
        records.append(record)
        record_payloads[record_filename] = record_content
        record_requires[record.id] = (action_key(action.id),)
        record_follows[record.id] = follows + (
            () if previous is None else (action_key(previous),)
        )
        previous = record.id
    return (
        PlannedStage(
            phase=PROPERTY,
            index=0,
            slug=CLUSTER_SLUG,
            description="cluster tables in place",
            payloads=payloads,
            batches=tuple(
                BuildBatch(
                    id=f"cluster-{target_id}",
                    target_id=target_id,
                    actions=tuple(actions),
                )
                for target_id, actions in by_target.items()
            ),
            requires=requires,
            follows=settles,
        ),
        PlannedStage(
            phase=PROPERTY,
            index=1,
            slug=RECORD_SLUG,
            description="record the clustering of each table clustered",
            payloads=record_payloads,
            batches=(
                BuildBatch(
                    id=RECORD_SLUG,
                    target_id=catalogue_target.id,
                    actions=tuple(records),
                ),
            ),
            requires=record_requires,
            follows=record_follows,
        ),
    )


def record_statement(identity, columns) -> str:
    """Set one Table's ``_.TableDictionary.[Cluster by]``."""

    from ..catalogue.claims import catalogue_columns
    from ..catalogue.render import NOW, InstallationScope
    from ..catalogue.tables import AUDIT_UPDATE_COLUMN
    from ..catalogue.tsql import identifier, literal, qualified_name, typed_literal

    table = TABLE_DICTIONARY
    schema, name = catalogue_columns(identity)
    scope = InstallationScope(identity.item.item_type, identity.item.item_name)
    return (
        f"UPDATE {qualified_name(table)}\n"
        f"SET {identifier(table.public_name_of(COLUMN))} = "
        f"{typed_literal(column_set(columns), table.column(COLUMN))}, "
        f"{identifier(table.public_name_of(AUDIT_UPDATE_COLUMN))} = {NOW}\n"
        f"WHERE {scope.predicate}\n"
        f"  AND {identifier(table.public_name_of('schema_name'))} = {literal(schema)}\n"
        f"  AND {identifier(table.public_name_of('object_name'))} = {literal(name)};"
    )


def clustering_effects(
    plan: ClusteringPlan, *, target_by_item
) -> tuple[PlannedEffect, ...]:
    """What a dry run says of each Table clustered in place."""

    effects = []
    for identity, columns in sorted(plan.in_place.items(), key=lambda p: str(p[0])):
        target = target_by_item[identity.item]
        effects.append(
            PlannedEffect(
                target.id,
                UPDATED,
                "table",
                identity.object_id.qualified,
                clustering_detail(columns, warehouse=target.kind == "warehouse"),
            )
        )
    return tuple(effects)


def clustering_detail(columns, *, warehouse: bool) -> str:
    """``clustered by A, B; content kept``, as a dry run says it.

    A Warehouse clusters a table by copying it, and the text says so.
    """

    named = ", ".join(columns)
    if warehouse:
        how = (
            f"copied into a table clustered by {named}"
            if columns
            else "copied into a table that is not clustered"
        )
    else:
        how = f"clustered by {named}" if columns else "clustering removed"
    return f"{how}; {CONTENT_KEPT}"
