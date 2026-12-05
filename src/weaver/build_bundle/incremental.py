"""Pure incremental selection from a prepared repository and trusted catalogue."""

from __future__ import annotations

from dataclasses import dataclass, field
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
from ..etl import helper_path
from .policy import BuildDirectives


def _ordered(values: Iterable[WeaverDocumentId]) -> tuple[WeaverDocumentId, ...]:
    return tuple(sorted(set(values), key=str))


@dataclass(frozen=True)
class Impact:
    """Signature classification plus existing descendants affected by changes.

    ``requested`` are installed objects a Build was told to rebuild though they
    may be unchanged. ``origins`` names, for each impacted descendant, the
    nearest root whose impact reached it.

    ``imported`` are installed objects whose code changed because they run a
    ``lib/`` helper that changed, through their own imports or a helper's. Each
    counts as changed; its origin is that helper, and ``through`` names the
    helper it imports itself where that is another one.

    ``set_aside`` are changed, imported or requested objects whose own change
    a ``no_impact`` instruction set aside and that no other impact reached.
    They are not impacted, and their readers are not impacted through them.
    """

    new: tuple[WeaverDocumentId, ...]
    changed: tuple[WeaverDocumentId, ...]
    impacted_descendants: tuple[WeaverDocumentId, ...]
    requested: tuple[WeaverDocumentId, ...] = ()
    imported: tuple[WeaverDocumentId, ...] = ()
    set_aside: tuple[WeaverDocumentId, ...] = ()
    origins: Mapping[WeaverDocumentId, WeaverDocumentId] = field(
        default_factory=dict, compare=False
    )
    through: Mapping[WeaverDocumentId, WeaverDocumentId] = field(
        default_factory=dict, compare=False
    )

    @property
    def impacted(self) -> tuple[WeaverDocumentId, ...]:
        """What this Build impacts and records as impacted (R3, R3a)."""

        return _ordered(
            (set(self.changed) | set(self.requested) | set(self.impacted_descendants))
            - set(self.set_aside)
        )

    def to_mapping(self) -> dict:
        return {
            "new": [str(value) for value in self.new],
            "changed": [str(value) for value in self.changed],
            "impacted_descendants": [str(value) for value in self.impacted_descendants],
            "requested": [str(value) for value in self.requested],
            "imported": [str(value) for value in self.imported],
            "set_aside": [str(value) for value in self.set_aside],
            "origins": _mapped(self.origins),
            "through": _mapped(self.through),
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
            imported=tuple(
                parse_installed_identity(value) for value in mapping.get("imported", ())
            ),
            set_aside=tuple(
                parse_installed_identity(value)
                for value in mapping.get("set_aside", ())
            ),
            origins=_parsed(mapping.get("origins")),
            through=_parsed(mapping.get("through")),
        )


def _mapped(values: Mapping) -> dict[str, str]:
    return {
        str(identity): str(other)
        for identity, other in sorted(values.items(), key=lambda pair: str(pair[0]))
    }


def _parsed(mapping) -> dict:
    return {
        parse_installed_identity(identity): parse_installed_identity(other)
        for identity, other in (mapping or {}).items()
    }


@dataclass(frozen=True)
class BuildSelection:
    """The complete, inspectable decision before bundle actions are rendered.

    Each set groups one :func:`outcome`; nothing downstream decides again.
    ``prohibited`` are kept by Prohibit rebuild: in ``selected_for_build``, so
    decertified and set Pending, but never dropped or created.
    ``materialised`` are mirrors copied in: in ``selected_for_build``, never
    dropped or created, their Bookmark kept. ``in_place`` are updated in place
    under ``no_impact``: in neither set, so nothing physical happens and
    publication merges their rows. ``alone`` are the objects ``no_impact``
    alone governs: the refusals check them, and their LoadStatus, Bookmark and
    build date stay. ``kept_date`` are decertified objects whose Registry row
    is published again with its previous build datetime, because nothing about
    them is recorded. ``overridden`` are the Prohibit rebuild objects a
    ``rebuild`` instruction resets. ``deregistered`` are the mirrors that stop
    being borrowed. ``directives`` is what the Build was asked, resolved.
    """

    impact: Impact
    prohibited: tuple[WeaverDocumentId, ...]
    selected_for_drop: tuple[WeaverDocumentId, ...]
    selected_for_build: tuple[WeaverDocumentId, ...]
    overridden: tuple[WeaverDocumentId, ...] = ()
    directives: BuildDirectives = field(default_factory=BuildDirectives)
    in_place: tuple[WeaverDocumentId, ...] = ()
    kept_date: tuple[WeaverDocumentId, ...] = ()
    materialised: tuple[WeaverDocumentId, ...] = ()
    alone: tuple[WeaverDocumentId, ...] = ()
    deregistered: tuple[WeaverDocumentId, ...] = ()

    def to_mapping(self) -> dict:
        return {
            "impact": self.impact.to_mapping(),
            "prohibited": [str(value) for value in self.prohibited],
            "selected_for_drop": [str(value) for value in self.selected_for_drop],
            "selected_for_build": [str(value) for value in self.selected_for_build],
            "overridden": [str(value) for value in self.overridden],
            "directives": self.directives.to_mapping(),
            "in_place": [str(value) for value in self.in_place],
            "kept_date": [str(value) for value in self.kept_date],
            "materialised": [str(value) for value in self.materialised],
            "alone": [str(value) for value in self.alone],
            "deregistered": [str(value) for value in self.deregistered],
        }

    @classmethod
    def from_mapping(cls, mapping) -> "BuildSelection":
        def parsed(key):
            return tuple(
                parse_installed_identity(value) for value in mapping.get(key, ())
            )

        return cls(
            impact=Impact.from_mapping(mapping.get("impact", {})),
            prohibited=parsed("prohibited"),
            selected_for_drop=parsed("selected_for_drop"),
            selected_for_build=parsed("selected_for_build"),
            overridden=parsed("overridden"),
            directives=BuildDirectives.from_mapping(mapping.get("directives")),
            in_place=parsed("in_place"),
            kept_date=parsed("kept_date"),
            materialised=parsed("materialised"),
            alone=parsed("alone"),
            deregistered=parsed("deregistered"),
        )

    def cause(self, identity) -> str | None:
        """Why this Build rebuilds or keeps ``identity``, as a person reads it.

        ``None`` for an object nothing reached, and for a new one.
        """

        from .policy import NO_IMPACT, REBUILD

        directives = self.directives
        if identity in self.impact.requested:
            reason = directives.label(identity, REBUILD)
        elif identity in self.impact.changed:
            reason = "changed"
        elif identity in self.impact.imported:
            reason = self._imports(identity)
        elif identity in self.impact.origins:
            reason = f"impact from {_shown(self.impact.origins[identity], identity)}"
        elif identity in self.impact.impacted:
            reason = "source rebuilt in an earlier Build"
        else:
            return None
        if identity in self.impact.set_aside:
            label = directives.label(identity, NO_IMPACT)
            return f"{reason}; readers not impacted, by {label}"
        return reason

    def _imports(self, identity) -> str:
        """Why an object that runs a changed helper is rebuilt."""

        from .policy import REBUILD

        helper = self.impact.origins[identity]
        if helper in self.impact.changed:
            how = "which changed"
        elif helper in self.impact.new:
            how = "which is new"
        elif helper in self.impact.requested:
            how = f"rebuilt by {self.directives.label(helper, REBUILD)}"
        else:
            how = "which was removed"
        reason = f"imports {_shown(helper, identity)}, {how}"
        through = self.impact.through.get(identity)
        if through is not None:
            reason += f", through {_shown(through, identity)}"
        return reason


def _shown(identity, beside) -> str:
    """``identity`` as a person reads it beside ``beside``: short in one item."""

    from ..etl import helper_path

    helper = helper_path(identity)
    if helper is not None:
        return helper if identity.item == beside.item else f"{identity.item}/{helper}"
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
        for node in graph.descendants(str(destination)):
            consumer = by_text.get(node)
            if consumer is None or consumer.item not in bound:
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
) -> Impact:
    """Classify selected nodes and propagate impact from each root (R3).

    An installed object is changed when its Registry signature differs from
    its document, or when it runs a ``lib/`` helper that changed, through its
    own imports or a helper's (:func:`helper_reach`). A helper whose Registry
    row differs from its bytes, that has none, that ``rebuild`` names or that
    was removed changes every installed object running it.

    Roots are changed objects and installed objects named in ``rebuild``,
    except where ``no_impact`` names them, plus freshness's ``stale_consumers``
    and selected semantic models. Every installed, selected descendant of a
    root is impacted: nothing in between stops impact. Logical shortcut
    destinations carry it across items; unselected items are deferred, and
    selected identities absent from the graph end propagation.

    A ``no_impact`` instruction sets aside only its object's own change: a
    named helper changes none of its importers, and a named object starts no
    impact. An ancestor's impact that reaches either is not set aside.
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
    items = {identity.item for identity in selected_set}
    helpers = {identity for identity in selected_set if helper_path(identity)}
    reach = helper_reach(
        repository,
        roots=(
            {
                identity
                for identity in helpers
                if installed.get(identity) != declared[identity]
                or identity in requested
            }
            | {
                identity
                for identity in registered
                if identity.item in items
                and identity not in selected_set
                and helper_path(identity)
            }
        )
        - no_impact,
    )
    runs = _running(repository, selected_set)
    imported = {
        runs[document]: found
        for document, found in reach.items()
        if runs.get(document) in existing and runs[document] not in changed | requested
    }
    own = changed | requested | set(imported)
    stale = {
        identity
        for identity in stale_consumers
        if identity in existing and identity in selected_set
    }
    # Selected models deploy even when their effective signatures are equal.
    roots = (
        (own - no_impact)
        | stale
        | {
            identity
            for identity in selected_set
            if isinstance(identity, WeaverDocumentId) and identity.shape == MODEL_SHAPE
        }
    )
    impacted = set(roots)
    origins: dict[WeaverDocumentId, WeaverDocumentId] = {
        identity: found.origin for identity, found in imported.items()
    }
    graph = repository.dependency_graph
    if graph is not None:
        by_text = {str(identity): identity for identity in selected_set}
        # The root nearest a descendant names its impact: downstream roots go
        # first, and the first root to reach a descendant is recorded.
        position = {name: index for index, name in enumerate(graph.order())}
        for root in sorted(
            roots, key=lambda root: (-position.get(str(root), -1), str(root))
        ):
            # Some selected identities are not graph nodes: runtime
            # artefacts, schema shortcuts and physical shortcut destinations end
            # propagation because nothing declares a dependency on them here.
            if str(root) not in graph:
                continue
            for node in graph.descendants(str(root)):
                descendant = by_text.get(node)
                if descendant is None or descendant not in existing:
                    continue
                impacted.add(descendant)
                if descendant not in roots:
                    origins.setdefault(descendant, root)

    return Impact(
        new=_ordered(new),
        changed=_ordered(changed),
        impacted_descendants=_ordered(impacted - changed - requested),
        requested=_ordered(requested),
        imported=_ordered(imported),
        set_aside=_ordered(own - impacted),
        origins=origins,
        through={
            identity: found.through
            for identity, found in imported.items()
            if found.through is not None
        },
    )


@dataclass(frozen=True)
class HelperReach:
    """How one Python document reaches a helper: ``origin``, through ``through``.

    ``through`` is the helper the document imports itself, where that is not
    ``origin``.
    """

    origin: WeaverDocumentId
    through: WeaverDocumentId | None = None


def helper_reach(
    repository: WeaverRepository,
    *,
    roots: Iterable[WeaverDocumentId],
) -> dict[WeaverDocumentId, HelperReach]:
    """Which Python documents run each root helper.

    ``roots`` are deployed helper identities; a root the repository no longer
    holds is a removed helper, reached by whoever still imports it. Imports
    are followed backwards from each root, through every helper of its item,
    so a document importing a helper that imports a root runs it too.

    A document reached from several roots takes the nearest, by imports
    between them, then by name.
    """

    from collections import deque

    from ..declaration.helpers import module_path
    from ..etl import helper_identity

    index = repository.helper_imports
    best: dict[WeaverDocumentId, tuple[tuple[int, str], HelperReach]] = {}
    by_item: dict[WeaverItemId, list[WeaverDocumentId]] = {}
    for root in roots:
        by_item.setdefault(root.item, []).append(root)

    def module(identity) -> tuple[str, ...]:
        return tuple(helper_path(identity)[: -len(".py")].split("/"))

    for item in sorted(by_item, key=str):
        present = set(index.helpers.get(item, {}))
        removed = [
            module(root) for root in by_item[item] if module(root) not in present
        ]
        importers = index.imported_by(item, removed=removed)
        for root in sorted(by_item[item], key=str):
            start = module(root)
            queue = deque([(start, 0)])
            seen = {start}
            while queue:
                current, depth = queue.popleft()
                imported = helper_identity(item, module_path(current))
                for importer in importers.get(current, ()):
                    if isinstance(importer, tuple):
                        if importer not in seen:
                            seen.add(importer)
                            queue.append((importer, depth + 1))
                        continue
                    found = HelperReach(root, None if imported == root else imported)
                    key = (depth, str(root))
                    if importer not in best or key < best[importer][0]:
                        best[importer] = (key, found)
    return {document: found for document, (_, found) in best.items()}


def _running(
    repository: WeaverRepository, selected: set[WeaverDocumentId]
) -> dict[WeaverDocumentId, WeaverDocumentId]:
    """The selected object a Build rebuilds when each Python document's code changes.

    A table or folder is its own; a validation, which Build only deploys, is
    the module it compiles to.
    """

    from ..etl import runtime_artefacts

    validations = {
        artefact.origin: artefact.identity
        for artefact in runtime_artefacts(repository)
        if artefact.is_validation and artefact.origin is not None
    }
    found = {}
    for identity in repository.helper_imports.documents:
        target = validations.get(identity, identity)
        if target in selected:
            found[identity] = target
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


def prohibits_rebuild(repository, identity) -> bool:
    source = repository.source_documents.get(identity)
    return source is not None and bool(source.document.prohibit_rebuild)


#: What a Build does to one touched object; :func:`outcome` decides it.
#: Dropped and built again (a pointer reached is refreshed in place).
REBUILT = "rebuilt"
#: Kept by Prohibit rebuild: data and Bookmark kept, Pending, decertified.
KEPT = "kept"
#: Copied in from its mirror source, Bookmark kept.
MATERIALISED = "materialised"
#: Under ``no_impact``: properties updated, data and definition untouched.
IN_PLACE = "in place"


@dataclass(frozen=True)
class Outcome:
    """What a Build does to one touched object, as :func:`outcome` decides it.

    ``action`` is :data:`REBUILT`, :data:`KEPT`, :data:`MATERIALISED` or
    :data:`IN_PLACE`. ``recorded``: its impact is recorded, so its build date
    moves (R3a); otherwise a rebuilt or copied object keeps its date.
    ``alone``: ``no_impact`` alone governs it, so the refusals apply and its
    LoadStatus, Bookmark and build date stay. ``asks_first``: ``rebuild``
    overrides its Prohibit rebuild.
    """

    action: str
    recorded: bool
    alone: bool = False
    asks_first: bool = False


def outcome(
    *,
    changed: bool,
    reached: bool,
    rebuild: bool,
    no_impact: bool,
    prohibit_rebuild: bool,
    mirror: bool,
    pointer: bool = False,
    stores_data: bool = True,
) -> Outcome | None:
    """What a Build does to one installed object, by the rules in precedence order.

    AGENTS.md, Build selection, states the rules this applies. ``changed``:
    its document, or a ``lib/`` helper it runs, changed. ``reached``: impact
    arrives at it from a changed ancestor; passing true for an object whose
    own change counts gives the same result. ``prohibit_rebuild``: its
    document says Prohibit rebuild. ``mirror``: ``_.Mirror`` records it as a
    borrowed Table or Folder a copy can bring in. ``pointer``: where it is
    installed it holds none of its own data (a shortcut, or anything
    borrowed), so Prohibit rebuild keeps nothing. ``stores_data``: false for a
    View, a shortcut and a ``lib/`` helper, whose definition is all they are.

    ``None`` for an object nothing touches.
    """

    if not (changed or rebuild or reached):
        return None
    recorded = reached or not no_impact  # R3a: exactly when R3 applies
    if rebuild:
        # A mirror too: built fresh, not copied in.
        return Outcome(
            REBUILT, recorded, asks_first=prohibit_rebuild and (mirror or not pointer)
        )
    alone = no_impact and not reached
    if mirror:
        # R4: what production keeps is copied in; what it drops is built fresh.
        kept = alone or prohibit_rebuild
        return Outcome(MATERIALISED if kept else REBUILT, recorded, alone=alone)
    if alone:
        # Rule 4. What stores no data is rebuilt with its new definition.
        return Outcome(IN_PLACE if stores_data else REBUILT, recorded, alone=True)
    if prohibit_rebuild and not pointer:
        return Outcome(KEPT, recorded)  # R5
    return Outcome(REBUILT, recorded)  # R3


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
    """Decide what a Build creates, drops, keeps, copies in and rebuilds.

    :func:`determine_impact` walks impact once, :func:`outcome` decides each
    touched object once, and this only groups the outcomes. An object
    ``no_impact`` alone governs is refused before any work when its Registry
    row disagrees with its kind
    (:func:`~weaver.build_bundle.in_place.refuse_ineligible`).
    """

    from ..declaration.metadata import VIEW
    from .materialisation import materialisable

    selected = set(selected)
    mirrored = set(mirrored)
    stale_consumers = set(stale_consumers)
    directives = directives or BuildDirectives()
    physical_types = _physical_types(
        repository, selected=selected, inventories=inventories
    )
    impact = determine_impact(
        repository,
        registered,
        selected=selected,
        stale_consumers=stale_consumers,
        physical_types=physical_types,
        rebuild=directives.rebuild,
        no_impact=directives.no_impact,
    )
    requested = set(impact.requested)
    impacted = set(impact.impacted)
    changed = set(impact.changed) | set(impact.imported)
    mirrors = materialisable(repository, selected, mirrored)
    pointers = shortcut_destinations(repository)
    # A View, a shortcut and a ``lib/`` helper: the definition is all they are.
    definitions = pointers | {
        identity
        for identity in selected
        if helper_path(identity)
        or getattr(repository.source_documents.get(identity), "kind", None) == VIEW
    }
    decided = {
        identity: outcome(
            changed=identity in changed,
            reached=identity in impacted,
            rebuild=identity in requested,
            no_impact=identity in directives.no_impact,
            prohibit_rebuild=prohibits_rebuild(repository, identity),
            mirror=identity in mirrors,
            pointer=installed_as_pointer(registered, mirrored, identity),
            stores_data=identity not in definitions,
        )
        for identity in impacted | set(impact.set_aside)
    }
    alone = {identity for identity, found in decided.items() if found.alone}
    if alone:
        from .in_place import refuse_ineligible

        refuse_ineligible(
            alone,
            repository=repository,
            registered=registered,
            inventories=inventories,
            mirrored=mirrored,
            pointers=pointers,
            directives=directives,
        )

    def having(action) -> set[WeaverDocumentId]:
        return {
            identity for identity, found in decided.items() if found.action == action
        }

    rebuilt, kept = having(REBUILT), having(KEPT)
    in_place, materialised = having(IN_PLACE), having(MATERIALISED)
    # A reached pointer is refreshed over its address, not dropped.
    refreshed = set(impact.impacted_descendants) & pointers
    models = {
        identity
        for identity in selected
        if (isinstance(identity, WeaverDocumentId) and identity.shape == MODEL_SHAPE)
        or identity.item in repository.reports
    }
    selected_for_drop = rebuilt - refreshed - models
    selected_for_build = set(impact.new) | rebuilt | kept | materialised
    return BuildSelection(
        impact=impact,
        prohibited=_ordered(kept),
        selected_for_drop=_ordered(selected_for_drop),
        selected_for_build=_ordered(selected_for_build),
        overridden=_ordered(
            identity for identity, found in decided.items() if found.asks_first
        ),
        directives=directives,
        in_place=_ordered(in_place),
        kept_date=_ordered(
            identity
            for identity, found in decided.items()
            if not found.recorded and identity in selected_for_build
        ),
        materialised=_ordered(materialised),
        alone=_ordered(alone),
        # Copied in or built fresh, a mirror stops being borrowed.
        deregistered=_ordered(selected_for_build & mirrored),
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
