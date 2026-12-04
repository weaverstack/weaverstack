"""Pure incremental selection from a prepared repository and trusted catalogue."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Iterable, Mapping

from ..catalogue.state import RegisteredDocument
from ..catalogue.tables import ROLE_SHORTCUT
from ..declaration.model import (
    MODEL_SHAPE,
    WeaverDocumentId,
    WeaverItemId,
    WeaverRepository,
    parse_installed_identity,
)
from ..errors import BuildError
from .policy import BuildDirectives


def _ordered(values: Iterable[WeaverDocumentId]) -> tuple[WeaverDocumentId, ...]:
    return tuple(sorted(set(values), key=str))


@dataclass(frozen=True)
class Impact:
    """Signature classification plus existing descendants affected by changes.

    ``requested`` are installed objects a Build was told to rebuild though they
    may be unchanged. ``origins`` names, for each impacted descendant, the
    nearest root whose impact reached it. ``held`` are installed objects impact reached
    and a ``no_impact`` instruction kept: neither rebuilt nor passed through.
    """

    new: tuple[WeaverDocumentId, ...]
    changed: tuple[WeaverDocumentId, ...]
    impacted_descendants: tuple[WeaverDocumentId, ...]
    requested: tuple[WeaverDocumentId, ...] = ()
    held: tuple[WeaverDocumentId, ...] = ()
    origins: Mapping[WeaverDocumentId, WeaverDocumentId] = field(
        default_factory=dict, compare=False
    )

    @property
    def impacted(self) -> tuple[WeaverDocumentId, ...]:
        return _ordered(
            set(self.changed) | set(self.requested) | set(self.impacted_descendants)
        )

    def to_mapping(self) -> dict:
        return {
            "new": [str(value) for value in self.new],
            "changed": [str(value) for value in self.changed],
            "impacted_descendants": [str(value) for value in self.impacted_descendants],
            "requested": [str(value) for value in self.requested],
            "held": [str(value) for value in self.held],
            "origins": {
                str(identity): str(origin)
                for identity, origin in sorted(
                    self.origins.items(), key=lambda pair: str(pair[0])
                )
            },
        }

    @classmethod
    def from_mapping(cls, mapping) -> "Impact":
        changed = tuple(
            parse_installed_identity(value) for value in mapping.get("changed", ())
        )
        descendants = mapping.get("impacted_descendants")
        if descendants is None:
            descendants = tuple(
                value
                for value in mapping.get("impacted", ())
                if parse_installed_identity(value) not in set(changed)
            )
        return cls(
            new=tuple(
                parse_installed_identity(value) for value in mapping.get("new", ())
            ),
            changed=changed,
            impacted_descendants=tuple(
                parse_installed_identity(value) for value in descendants
            ),
            requested=tuple(
                parse_installed_identity(value)
                for value in mapping.get("requested", ())
            ),
            held=tuple(
                parse_installed_identity(value) for value in mapping.get("held", ())
            ),
            origins={
                parse_installed_identity(identity): parse_installed_identity(origin)
                for identity, origin in (mapping.get("origins") or {}).items()
            },
        )


@dataclass(frozen=True)
class BuildSelection:
    """The complete, inspectable decision before bundle actions are rendered.

    ``overridden`` are the Prohibit rebuild objects a ``rebuild`` instruction
    drops and rebuilds. ``directives`` is what the Build was asked, resolved.
    """

    impact: Impact
    prohibited: tuple[WeaverDocumentId, ...]
    selected_for_drop: tuple[WeaverDocumentId, ...]
    selected_for_build: tuple[WeaverDocumentId, ...]
    overridden: tuple[WeaverDocumentId, ...] = ()
    directives: BuildDirectives = field(default_factory=BuildDirectives)

    def to_mapping(self) -> dict:
        return {
            "impact": self.impact.to_mapping(),
            "prohibited": [str(value) for value in self.prohibited],
            "selected_for_drop": [str(value) for value in self.selected_for_drop],
            "selected_for_build": [str(value) for value in self.selected_for_build],
            "overridden": [str(value) for value in self.overridden],
            "directives": self.directives.to_mapping(),
        }

    @classmethod
    def from_mapping(cls, mapping) -> "BuildSelection":
        return cls(
            impact=Impact.from_mapping(mapping.get("impact", {})),
            prohibited=tuple(
                parse_installed_identity(value)
                for value in mapping.get("prohibited", ())
            ),
            selected_for_drop=tuple(
                parse_installed_identity(value)
                for value in mapping.get("selected_for_drop", ())
            ),
            selected_for_build=tuple(
                parse_installed_identity(value)
                for value in mapping.get("selected_for_build", ())
            ),
            overridden=tuple(
                parse_installed_identity(value)
                for value in mapping.get("overridden", ())
            ),
            directives=BuildDirectives.from_mapping(mapping.get("directives")),
        )

    def cause(self, identity) -> str | None:
        """Why this Build rebuilds or keeps ``identity``, as a person reads it.

        ``None`` for an object nothing reached, and for a new one.
        """

        from .policy import NO_IMPACT, REBUILD

        directives = self.directives
        if identity in self.impact.held:
            origin = self.impact.origins.get(identity)
            if origin is None:
                return directives.label(identity, NO_IMPACT)
            return (
                f"{directives.label(origin, NO_IMPACT)} on {_shown(origin, identity)}"
            )
        if identity in self.impact.requested:
            reason = directives.label(identity, REBUILD)
        elif identity in self.impact.changed:
            reason = "changed"
        elif identity in self.impact.origins:
            reason = f"impact from {_shown(self.impact.origins[identity], identity)}"
        elif identity in self.impact.impacted:
            reason = "source rebuilt in an earlier Build"
        else:
            return None
        cut = directives.label(identity, NO_IMPACT)
        if cut is not None and identity not in self.prohibited:
            return f"{reason}; impact stops here by {cut}"
        return reason


def _shown(identity, beside) -> str:
    """``identity`` as a person reads it beside ``beside``: short in one item."""

    object_id = getattr(identity, "object_id", None)
    if object_id is not None and identity.item == beside.item:
        return object_id.qualified
    return str(identity)


def _as_instant(value) -> datetime | None:
    """Return a comparable build datetime from a native or serialised value.

    Spark hands back a ``datetime``; a hand-built catalogue or a JSON round trip
    hands back its string. Other values mean no build datetime.
    """

    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def stale_through_shortcuts(
    repository: WeaverRepository,
    registered: Mapping[WeaverDocumentId, RegisteredDocument],
    *,
    bound_items: Iterable[WeaverItemId],
) -> tuple[WeaverDocumentId, ...]:
    """Return bound shortcut nodes older than the upstream node they depend on.

    Registry timestamps carry cross-item freshness across separate builds, where
    declaration signatures no longer reveal an earlier producer rebuild. For
    ``source <= pointer <= consumer``, a stale pointer or consumer becomes an
    impact root. Missing rows remain new-installation cases.

    Skip the source comparison for ``Warehouse/_weaver`` because a fork records
    its own catalogue-item time alongside source catalogue times. Pointer-to-consumer
    comparisons remain valid.

    A reader in the pointer's own item is compared only behind the catalogue
    item, where the pointer's age is all there is to go on. Otherwise a Build
    that refreshes a pointer either rebuilds every reader in its item that
    impact reaches or publishes nothing, so such a reader dated before its
    pointer was kept deliberately, by Prohibit rebuild or a ``no_impact``
    instruction, and stays kept, as does everything that reads the pointer
    only through it.
    """

    from ..catalogue.builtin import BUILTIN_ITEM

    graph = repository.dependency_graph
    if graph is None:
        return ()
    bound = set(bound_items)
    by_text = {str(identity): identity for identity in registered}
    behind = []
    for shortcut in repository.logical_shortcuts:
        destination = shortcut.destination
        if destination.item not in bound or str(destination) not in graph:
            continue
        source = registered.get(shortcut.source)
        pointer = registered.get(destination)
        if source is None or pointer is None:
            continue
        pointer_datetime = _as_instant(pointer.build_datetime)
        if shortcut.source.item != BUILTIN_ITEM:
            source_datetime = _as_instant(source.build_datetime)
            if source_datetime is None:
                continue
            if pointer_datetime is None or source_datetime > pointer_datetime:
                behind.append(destination)
                continue
        if pointer_datetime is None:
            # Nothing below it orders against a pointer with no instant, and
            # the source comparison is the one this chain skips.
            continue
        behind_catalogue = shortcut.source.item == BUILTIN_ITEM

        def kept(node, item=destination.item, behind_catalogue=behind_catalogue):
            consumer = by_text.get(node)
            return (
                consumer is not None and consumer.item == item and not behind_catalogue
            )

        for node in graph.descendants(str(destination), stop=kept):
            consumer = by_text.get(node)
            if consumer is None or consumer.item not in bound or kept(node):
                continue
            consumer_datetime = _as_instant(registered[consumer].build_datetime)
            if consumer_datetime is None or pointer_datetime > consumer_datetime:
                behind.append(consumer)
    return _ordered(behind)


def shortcut_destinations(repository: WeaverRepository) -> set[WeaverDocumentId]:
    """Every destination this repository declares a pointer at, logical or not."""

    return {declaration.destination for declaration in repository.shortcuts} | {
        shortcut.destination for shortcut in repository.logical_shortcuts
    }


def declared_signatures(
    repository: WeaverRepository,
    selected: Iterable[WeaverDocumentId],
) -> dict[WeaverDocumentId, str]:
    """Return each selected node's source-derived Registry signature.

    Documents use their physical signatures, shortcuts sign the destination and
    source pair, and runtime artefacts sign their rendered content.
    """

    from ..etl import artefacts_by_identity, runtime_artefacts

    shortcuts = {
        shortcut.destination: shortcut for shortcut in repository.logical_shortcuts
    }
    shortcuts.update(
        {declaration.destination: declaration for declaration in repository.shortcuts}
    )
    installed = artefacts_by_identity(runtime_artefacts(repository))
    signatures: dict[WeaverDocumentId, str] = {}
    for identity in selected:
        declaration = shortcuts.get(identity)
        artefact = installed.get(identity)
        if isinstance(identity, WeaverDocumentId) and identity.shape == MODEL_SHAPE:
            signatures[identity] = repository.semantic_models[identity.item].signature
        elif identity.item in repository.reports:
            signatures[identity] = repository.reports[identity.item].signature
        elif declaration is not None:
            signatures[identity] = declaration.signature
        elif artefact is not None:
            signatures[identity] = artefact.signature
        else:
            signatures[identity] = repository.source_documents[
                identity
            ].physical_signature
    return signatures


def determine_impact(
    repository: WeaverRepository,
    registered: Mapping[WeaverDocumentId, RegisteredDocument],
    *,
    selected: Iterable[WeaverDocumentId],
    physical_types: Mapping[WeaverDocumentId, str],
    stale_consumers: Iterable[WeaverDocumentId] = (),
    rebuild: Iterable[WeaverDocumentId] = (),
    no_impact: Iterable[WeaverDocumentId] = (),
    kept: Iterable[WeaverDocumentId] = (),
) -> Impact:
    """Classify selected nodes and propagate impact from each root.

    Roots are changed objects, freshness's ``stale_consumers``, installed objects
    named in ``rebuild`` and selected semantic models. Logical shortcut
    destinations carry impact across items; unselected items are deferred, and
    selected identities absent from the graph end propagation.

    Impact passes through no object in ``no_impact`` or ``kept``. One impact
    reaches is held where it is: a ``no_impact`` object stays as installed, and
    a kept one is reported as impacted, for the caller to keep. A ``no_impact``
    object that changed or was named in ``rebuild`` is rebuilt, and its readers
    are not impacted.
    """

    selected_set = set(selected)
    physical_types = dict(physical_types)
    installed = {
        identity: document.signature
        for identity, document in registered.items()
        if identity in selected_set
    }
    declared = declared_signatures(repository, selected_set)
    new: set[WeaverDocumentId] = set()
    changed: set[WeaverDocumentId] = set()
    for identity in selected_set:
        signature = installed.get(identity)
        wanted = declared[identity]
        if identity not in physical_types:
            new.add(identity)
        elif signature != wanted:
            changed.add(identity)
    existing = set(physical_types)
    requested = set(rebuild) & selected_set & existing
    no_impact = set(no_impact) & selected_set
    stops = no_impact | (set(kept) - requested)
    rebuilt = changed | requested
    stale = {
        identity
        for identity in stale_consumers
        if identity in existing and identity in selected_set
    }
    # A stale object was reached by impact in an earlier Build, so a cut there
    # holds it like any other object impact reaches.
    held = (stale & no_impact) - rebuilt
    stale -= held

    # Selected models deploy even when their effective signatures are equal.
    roots = (
        rebuilt
        | stale
        | {
            identity
            for identity in selected_set
            if isinstance(identity, WeaverDocumentId) and identity.shape == MODEL_SHAPE
        }
    )
    impacted = set(roots)
    origins: dict[WeaverDocumentId, WeaverDocumentId] = {}
    graph = repository.dependency_graph
    if graph is not None:
        by_text = {str(identity): identity for identity in selected_set}

        def stop(node: str) -> bool:
            return by_text.get(node) in stops

        # The root nearest a descendant names its impact: downstream roots go
        # first, and the first root to reach a descendant is recorded.
        position = {name: index for index, name in enumerate(graph.order())}
        for root in sorted(
            roots, key=lambda root: (-position.get(str(root), -1), str(root))
        ):
            # Some selected identities are not graph nodes: runtime
            # artefacts, schema shortcuts and physical shortcut destinations end
            # propagation because nothing declares a dependency on them here.
            if root in stops or str(root) not in graph:
                continue
            for node in graph.descendants(str(root), stop=stop):
                descendant = by_text.get(node)
                if descendant is None or descendant not in existing:
                    continue
                if descendant in no_impact and descendant not in rebuilt:
                    held.add(descendant)
                    continue
                impacted.add(descendant)
                if descendant not in roots:
                    origins.setdefault(descendant, root)

    return Impact(
        new=_ordered(new),
        changed=_ordered(changed),
        impacted_descendants=_ordered(impacted - changed - requested),
        requested=_ordered(requested),
        held=_ordered(held - impacted),
        origins=origins,
    )


def relinked_pointers(
    repository: WeaverRepository,
    impact: Impact,
    *,
    no_impact: Iterable[WeaverDocumentId],
    selected: Iterable[WeaverDocumentId],
) -> dict[WeaverDocumentId, WeaverDocumentId]:
    """Pointers a cut refreshes in place without passing impact on.

    A pointer holds no data of its own, and freshness reads a pointer dated
    before its source as stale. A cut that left one undated would bring the
    impact it stopped back in the next Build. So each pointer a cut holds is
    refreshed over its own address, and so is each pointer standing directly
    on an object rebuilt under ``no_impact``, through other pointers only.
    Neither passes impact to its readers. The result names, for each pointer,
    the object whose cut it carries.
    """

    pointers = shortcut_destinations(repository)
    selected = set(selected)
    installed_pointers = pointers & selected
    found = {
        identity: identity for identity in impact.held if identity in installed_pointers
    }
    graph = repository.dependency_graph
    if graph is None:
        return found
    by_text = {str(identity): identity for identity in selected}
    impacted = set(impact.impacted)
    cut_roots = (set(impact.changed) | set(impact.requested)) & set(no_impact)
    for root in sorted(cut_roots, key=str):
        if str(root) not in graph:
            continue
        for node in graph.descendants(
            str(root), stop=lambda node: by_text.get(node) not in pointers
        ):
            pointer = by_text.get(node)
            if (
                pointer in installed_pointers
                and pointer not in impacted
                and pointer not in found
            ):
                found[pointer] = root
    return found


def installed_as_pointer(registered, mirrored, identity) -> bool:
    """Return whether the installed identity holds none of its own data.

    Shortcut roles identify ordinary pointers; ``_.Mirror`` identifies mirrors
    whose Registry row still records the logical object role.
    """

    document = registered.get(identity)
    if document is not None and document.object_role == ROLE_SHORTCUT:
        return True
    return identity in mirrored


def protected(repository, registered, mirrored, identity) -> bool:
    """Whether ``identity`` holds data its Prohibit rebuild protects.

    ``prohibit_rebuild`` protects owned data, not a pointer to another target.
    """

    source = repository.source_documents.get(identity)
    return (
        source is not None
        and source.document.prohibit_rebuild
        and not installed_as_pointer(registered, mirrored, identity)
    )


def select_build(
    repository: WeaverRepository,
    registered: Mapping[WeaverDocumentId, RegisteredDocument],
    *,
    selected: Iterable[WeaverDocumentId],
    inventories: Mapping[WeaverItemId, object],
    stale_consumers: Iterable[WeaverDocumentId] = (),
    mirrored: Iterable[WeaverDocumentId] = (),
    directives: BuildDirectives | None = None,
) -> BuildSelection:
    """Decide what a Build creates, drops and rebuilds.

    A Prohibit rebuild object impact reaches is kept, and impact goes no
    further through it: it was not rebuilt, so what reads it reads what it read
    before. Naming it in ``rebuild`` is the one override.
    """

    selected = set(selected)
    mirrored = set(mirrored)
    stale_consumers = set(stale_consumers)
    directives = directives or BuildDirectives()
    physical_types = _physical_types(
        repository, selected=selected, inventories=inventories
    )
    guarded = {
        identity
        for identity in selected
        if identity in physical_types
        and protected(repository, registered, mirrored, identity)
    }
    impact = determine_impact(
        repository,
        registered,
        selected=selected,
        stale_consumers=stale_consumers,
        physical_types=physical_types,
        rebuild=directives.rebuild,
        no_impact=directives.no_impact,
        kept=guarded,
    )
    requested = set(impact.requested)
    prohibited = (set(impact.impacted) & guarded) - requested
    relinked = relinked_pointers(
        repository, impact, no_impact=directives.no_impact, selected=selected
    )
    if relinked:
        origins = dict(impact.origins)
        for pointer, origin in relinked.items():
            if pointer != origin:
                origins.setdefault(pointer, origin)
        impact = replace(
            impact,
            held=_ordered(set(impact.held) | set(relinked)),
            origins=origins,
        )
    # Impacted descendants are refreshed in place. A pointer whose declared pair
    # changed, or that ``rebuild`` names, is replaced like any other node.
    pointers = shortcut_destinations(repository)
    untouched = set(impact.impacted_descendants) & pointers
    models = {
        identity
        for identity in selected
        if (isinstance(identity, WeaverDocumentId) and identity.shape == MODEL_SHAPE)
        or identity.item in repository.reports
    }
    selected_for_drop = set(impact.impacted) - prohibited - untouched - models
    refreshed = ((set(impact.impacted) & pointers) - prohibited) | set(relinked)
    return BuildSelection(
        impact=impact,
        prohibited=_ordered(prohibited),
        selected_for_drop=_ordered(selected_for_drop),
        selected_for_build=_ordered(
            set(impact.new)
            | selected_for_drop
            | refreshed
            | (set(impact.impacted) & models)
        ),
        overridden=_ordered(requested & guarded),
        directives=directives,
    )


def _physical_types(repository, *, selected, inventories) -> dict:
    missing = {
        identity.item for identity in selected if identity.item not in inventories
    }
    if missing:
        raise BuildError(
            "impact classification requires prepared target inventory for: "
            + ", ".join(sorted(map(str, missing)))
        )
    present = {}
    for identity in selected:
        inventory = inventories.get(identity.item)
        if inventory is None:
            continue
        object_type = inventory.physical_type(identity)
        if object_type is not None:
            present[identity] = object_type
    return present
