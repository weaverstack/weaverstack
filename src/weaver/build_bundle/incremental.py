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
from ..etl import helper_path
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

    ``imported`` are installed objects rebuilt because they run a ``lib/``
    helper that changed, through their own imports or a helper's. Each is a
    root, as if its own file had changed; its origin is that helper, and
    ``through`` names the helper it imports itself where that is another one.
    A held object's origin, where it has one, is the cut that kept it.
    """

    new: tuple[WeaverDocumentId, ...]
    changed: tuple[WeaverDocumentId, ...]
    impacted_descendants: tuple[WeaverDocumentId, ...]
    requested: tuple[WeaverDocumentId, ...] = ()
    held: tuple[WeaverDocumentId, ...] = ()
    imported: tuple[WeaverDocumentId, ...] = ()
    origins: Mapping[WeaverDocumentId, WeaverDocumentId] = field(
        default_factory=dict, compare=False
    )
    through: Mapping[WeaverDocumentId, WeaverDocumentId] = field(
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
            "imported": [str(value) for value in self.imported],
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
            held=tuple(
                parse_installed_identity(value) for value in mapping.get("held", ())
            ),
            imported=tuple(
                parse_installed_identity(value) for value in mapping.get("imported", ())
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

    ``overridden`` are the Prohibit rebuild objects a ``rebuild`` instruction
    drops and rebuilds. ``directives`` is what the Build was asked, resolved.

    ``in_place`` are changed Tables and Folders named in ``no_impact`` and not
    in ``rebuild``: the Build keeps their data and brings everything else up
    to the new document, so they are neither dropped nor built.
    ``materialised`` are such Tables and Folders that are borrowed through a
    mirror: the Build copies their source rows in, as it does for an edited
    borrowed Prohibit rebuild object. ``redefined`` are changed Views named
    the same way, whose definitions are replaced. None impacts its readers.
    """

    impact: Impact
    prohibited: tuple[WeaverDocumentId, ...]
    selected_for_drop: tuple[WeaverDocumentId, ...]
    selected_for_build: tuple[WeaverDocumentId, ...]
    overridden: tuple[WeaverDocumentId, ...] = ()
    directives: BuildDirectives = field(default_factory=BuildDirectives)
    in_place: tuple[WeaverDocumentId, ...] = ()
    redefined: tuple[WeaverDocumentId, ...] = ()
    materialised: tuple[WeaverDocumentId, ...] = ()

    @property
    def kept_data(self) -> tuple[WeaverDocumentId, ...]:
        """What ``no_impact`` alone keeps the data of: in place or materialised."""

        return _ordered(set(self.in_place) | set(self.materialised))

    def to_mapping(self) -> dict:
        return {
            "impact": self.impact.to_mapping(),
            "prohibited": [str(value) for value in self.prohibited],
            "selected_for_drop": [str(value) for value in self.selected_for_drop],
            "selected_for_build": [str(value) for value in self.selected_for_build],
            "overridden": [str(value) for value in self.overridden],
            "directives": self.directives.to_mapping(),
            "in_place": [str(value) for value in self.in_place],
            "redefined": [str(value) for value in self.redefined],
            "materialised": [str(value) for value in self.materialised],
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
            in_place=tuple(
                parse_installed_identity(value) for value in mapping.get("in_place", ())
            ),
            redefined=tuple(
                parse_installed_identity(value)
                for value in mapping.get("redefined", ())
            ),
            materialised=tuple(
                parse_installed_identity(value)
                for value in mapping.get("materialised", ())
            ),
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
        elif identity in self.impact.imported:
            reason = self._imports(identity)
        elif identity in self.impact.origins:
            reason = f"impact from {_shown(self.impact.origins[identity], identity)}"
        elif identity in self.impact.impacted:
            reason = "source rebuilt in an earlier Build"
        else:
            return None
        cut = directives.label(identity, NO_IMPACT)
        if identity in self.in_place:
            return f"{reason}; updated in place by {cut} (data kept)"
        if identity in self.materialised:
            return f"{reason}; materialised by {cut} (data kept)"
        if identity in self.redefined:
            return f"{reason}; redefined in place by {cut}"
        if cut is not None and identity not in self.prohibited:
            return f"{reason}; impact stops here by {cut}"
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


# --- the decision: rebuild, no_impact and Prohibit rebuild -------------------------
#
# 1. rebuild: the object is a candidate for normal treatment, as if its
#    signature had changed. This overrides Prohibit rebuild.
# 2. no_impact: the object is taken out of the change, as if its signature
#    had not changed, but its metadata, procedure and module still go
#    (refused unless its kinds agree: :mod:`.in_place`).
# 3. Both: rebuild decides the object itself, and its readers are not
#    impacted.
#
# Prohibit rebuild only stops the object's own rebuild: a changed one is kept
# and its readers are impacted; one impact merely reaches passes nothing on.

#: What a Build does to the object itself.
REBUILT = "rebuilt"
#: Kept, and brought up to its document in place: Prohibit rebuild.
KEPT = "kept"
#: Kept, and brought up to its document in place, by no_impact.
IN_PLACE = "in place"
#: Reached by impact, and left as installed by no_impact.
HELD = "held"


@dataclass(frozen=True)
class Treatment:
    """What happens to one object a Build reaches: ``itself``, and whether
    its readers are impacted."""

    itself: str
    readers: bool


def treatment(
    *, changed: bool, rebuild: bool, no_impact: bool, prohibit_rebuild: bool
) -> Treatment:
    """The decision for one changed, requested or reached object.

    ``changed`` is its own change, or its ``lib/`` helper's; otherwise impact
    reached it. ``prohibit_rebuild`` is Prohibit rebuild over data it holds.
    """

    if rebuild:  # 1, and 3 when no_impact names it too
        return Treatment(REBUILT, readers=not no_impact)
    if no_impact:  # 2
        return Treatment(IN_PLACE if changed else HELD, readers=False)
    if prohibit_rebuild:  # stops its own rebuild only
        return Treatment(KEPT, readers=changed)
    return Treatment(REBUILT, readers=True)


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

    Whether impact passes through an object, and whether one it reaches is
    held, is :func:`treatment`, given ``rebuild``, ``no_impact`` and
    ``kept``, the Prohibit rebuild objects holding data. A held object is
    reported in ``held``; every other one impact reaches is impacted, for
    :func:`select_build` to rebuild or keep.

    A ``lib/`` helper is not a graph node; what it changes is the code its
    importers run. A helper whose Registry row differs from its bytes, that
    has none, that ``rebuild`` names or that was removed makes every installed
    object running it, by its own imports or a helper's, a root as though its
    own file had changed (:func:`helper_reach`). A Python validation running
    it has its module redeployed, which resets its status. A helper in
    ``no_impact`` stops the import paths through it, and an object only a
    cut helper kept from impact is held.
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
    kept = set(kept)
    items = {identity.item for identity in selected_set}
    helpers = {identity for identity in selected_set if helper_path(identity)}
    reach, cut_off = helper_reach(
        repository,
        roots={
            identity
            for identity in helpers
            if installed.get(identity) != declared[identity] or identity in requested
        }
        | {
            identity
            for identity in registered
            if identity.item in items
            and identity not in selected_set
            and helper_path(identity)
        },
        cut=no_impact & helpers,
    )
    runs = _running(repository, selected_set)
    imported = {
        runs[document]: found
        for document, found in reach.items()
        if runs.get(document) in existing and runs[document] not in changed | requested
    }
    own = changed | set(imported)

    def treated(identity) -> Treatment:
        return treatment(
            changed=identity in own,
            rebuild=identity in requested,
            no_impact=identity in no_impact,
            prohibit_rebuild=identity in kept,
        )

    rebuilt = own | requested
    stale = {
        identity
        for identity in stale_consumers
        if identity in existing and identity in selected_set
    }
    # A stale object was reached by impact in an earlier Build, so it is
    # treated like any other object impact reaches.
    held = {
        identity for identity in stale - rebuilt if treated(identity).itself == HELD
    }
    stale -= held
    # What only a cut helper keeps from impact is held by that cut.
    kept_by_cut = {
        document: found.origin
        for document, found in cut_off.items()
        if runs.get(document) == document
        and document in existing
        and document not in rebuilt
    }
    held |= set(kept_by_cut)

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
    origins: dict[WeaverDocumentId, WeaverDocumentId] = {
        identity: found.origin for identity, found in imported.items()
    }
    graph = repository.dependency_graph
    if graph is not None:
        by_text = {str(identity): identity for identity in selected_set}

        def stop(node: str) -> bool:
            found = by_text.get(node)
            return found is not None and not treated(found).readers

        # The root nearest a descendant names its impact: downstream roots go
        # first, and the first root to reach a descendant is recorded.
        position = {name: index for index, name in enumerate(graph.order())}
        for root in sorted(
            roots, key=lambda root: (-position.get(str(root), -1), str(root))
        ):
            # Some selected identities are not graph nodes: runtime
            # artefacts, schema shortcuts and physical shortcut destinations end
            # propagation because nothing declares a dependency on them here.
            if str(root) not in graph or not treated(root).readers:
                continue
            for node in graph.descendants(str(root), stop=stop):
                descendant = by_text.get(node)
                if descendant is None or descendant not in existing:
                    continue
                if treated(descendant).itself == HELD:
                    held.add(descendant)
                    continue
                impacted.add(descendant)
                if descendant not in roots:
                    origins.setdefault(descendant, root)

    held -= impacted
    for identity, origin in kept_by_cut.items():
        if identity in held:
            origins[identity] = origin
    return Impact(
        new=_ordered(new),
        changed=_ordered(changed),
        impacted_descendants=_ordered(impacted - changed - requested),
        requested=_ordered(requested),
        held=_ordered(held),
        imported=_ordered(imported),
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
    cut: Iterable[WeaverDocumentId] = (),
) -> tuple[dict[WeaverDocumentId, HelperReach], dict[WeaverDocumentId, HelperReach]]:
    """Which Python documents run each root helper, and which only a cut stops.

    ``roots`` and ``cut`` are deployed helper identities; a root the
    repository no longer holds is a removed helper, reached by whoever still
    imports it. Imports are followed backwards from each root, through every
    helper of its item, so a document importing a helper that imports a root
    runs it too. A path ends at a helper in ``cut``: the first result holds
    the documents some uncut path reaches, the second those that every path
    reaching them crosses a cut, with that cut as origin.

    A document reached from several roots takes the nearest, by imports
    between them, then by name.
    """

    from collections import deque

    from ..declaration.helpers import module_path
    from ..etl import helper_identity

    cut = set(cut)
    index = repository.helper_imports
    best: dict[WeaverDocumentId, tuple[tuple[int, str], HelperReach]] = {}
    stopped: dict[WeaverDocumentId, tuple[tuple[int, str], HelperReach]] = {}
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
            blocker = root if root in cut else None
            queue = deque([(start, blocker, 0)])
            seen = {(start, blocker is None)}
            while queue:
                current, blocker, depth = queue.popleft()
                imported = helper_identity(item, module_path(current))
                for importer in importers.get(current, ()):
                    if isinstance(importer, tuple):
                        helper = helper_identity(item, module_path(importer))
                        after = blocker or (helper if helper in cut else None)
                        state = (importer, after is None)
                        if state not in seen:
                            seen.add(state)
                            queue.append((importer, after, depth + 1))
                        continue
                    origin = root if blocker is None else blocker
                    found = HelperReach(
                        origin, None if imported == origin else imported
                    )
                    chosen = best if blocker is None else stopped
                    key = (depth, str(root))
                    if importer not in chosen or key < chosen[importer][0]:
                        chosen[importer] = (key, found)
    reached = {document: found for document, (_, found) in best.items()}
    return reached, {
        document: found
        for document, (_, found) in stopped.items()
        if document not in reached
    }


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
    cut_roots = (
        set(impact.changed) | set(impact.requested) | set(impact.imported)
    ) & set(no_impact)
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

    Each object impact reaches is given its :func:`treatment`. One rebuilt is
    dropped and built; one Prohibit rebuild keeps is ``prohibited``; one
    ``no_impact`` keeps is decided by :func:`updated_in_place`.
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
    own = set(impact.changed) | set(impact.imported)
    itself = {
        identity: treatment(
            changed=identity in own,
            rebuild=identity in requested,
            no_impact=identity in directives.no_impact,
            prohibit_rebuild=identity in guarded,
        ).itself
        for identity in impact.impacted
    }
    prohibited = {identity for identity, done in itself.items() if done == KEPT}
    in_place, redefined, materialised = updated_in_place(
        repository,
        {identity for identity, done in itself.items() if done == IN_PLACE},
        directives,
        registered=registered,
        mirrored=mirrored,
        inventories=inventories,
    )
    relinked = relinked_pointers(
        repository,
        impact,
        no_impact=set(directives.no_impact) - in_place - redefined,
        selected=selected,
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
    selected_for_drop = (
        set(impact.impacted) - prohibited - untouched - models - in_place
    )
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
        in_place=_ordered(in_place),
        redefined=_ordered(redefined),
        materialised=_ordered(materialised),
    )


def updated_in_place(
    repository,
    candidates: set[WeaverDocumentId],
    directives: BuildDirectives,
    *,
    registered,
    mirrored,
    inventories,
) -> tuple[set[WeaverDocumentId], set[WeaverDocumentId], set[WeaverDocumentId]]:
    """How ``no_impact`` keeps each changed object it alone names, and how.

    Each of ``candidates`` (:data:`IN_PLACE` by :func:`treatment`) is decided
    once, by
    :func:`~weaver.build_bundle.in_place.eligibility`, from the kind its
    document declares, the kind its Registry row records and the kind that is
    installed. For a borrowed object, one ``mirrored`` holds, what is
    installed is its mirror's shortcut, so only the first two are compared.

    It returns three sets. A Table or Folder keeping its kind keeps its data
    in place: the first. A View keeping its kind is redefined: the second. A
    borrowed Table or Folder keeping its kind is materialised: the third. A
    pointer keeping its kind, and a new object with no Registry row and
    nothing installed, follow the ordinary rules. Any disagreement refuses the
    Build here, before any work: a change of kind is never metadata and
    procedures only.
    """

    from . import in_place as eligible
    from .policy import NO_IMPACT

    pointers = shortcut_destinations(repository)
    kept = {
        eligible.IN_PLACE: set(),
        eligible.REDEFINE: set(),
        eligible.MATERIALISE: set(),
    }
    refused = []
    for identity in sorted(candidates, key=str):
        inventory = inventories.get(identity.item)
        declared = eligible.declared_kind(
            repository,
            identity,
            pointers=pointers,
            warehouse=getattr(inventory, "kind", None) == "warehouse",
        )
        recorded = eligible.registered_kind(registered, identity)
        if declared is None and (
            recorded is None or recorded.type not in ("table", "view", "folder")
        ):
            # A lib/ helper or a validation: a runtime artefact, deployed as ever.
            continue
        installed = eligible.installed_kind(inventory, identity)
        decided = eligible.eligibility(
            declared, recorded, installed, borrowed=identity in mirrored
        )
        if decided in kept:
            kept[decided].add(identity)
        elif decided in eligible.REFUSED:
            label = directives.label(identity, NO_IMPACT)
            refused.append((identity, label, declared, recorded, installed))
    eligible.refuse_ineligible(refused)
    return (
        kept[eligible.IN_PLACE],
        kept[eligible.REDEFINE],
        kept[eligible.MATERIALISE],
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
