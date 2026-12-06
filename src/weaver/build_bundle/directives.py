"""What a Build is asked to rebuild or keep, and whose own change goes no further.

A Build rebuilds what changed and, by impact, every installed object that reads
it, or runs a ``lib/`` helper that changed. A :class:`BuildRequest` adds three
kinds of instruction, each a regular expression over object names in the
selected items. Two answer what happens to the object itself: ``rebuild``
resets its data as though its definition had changed, overriding Prohibit
rebuild after asking, and ``no_rebuild`` keeps its data while its new
definition applies, as Prohibit rebuild does, for this Build. Naming one object
in both is refused. ``no_impact`` answers whether its own change goes further:
its readers are not impacted and its build date stays. It does not set aside
impact that reaches the object from a changed ancestor. AGENTS.md, Build
selection, states the rules; :func:`~weaver.build_bundle.selection.outcome`
applies them.

A helper is named by its path within its item, ``lib/dates.py``, or with the
item, ``Lakehouse/Sales/lib/dates.py``.

Instructions come from the command line and from a build selection file, which
writes the same lists down. Both apply in full each time they are given.
Resolution is pure: it reads the repository and the selected items, and the
planner freezes its result into the plan.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from ..declaration.model import WeaverDocumentId, parse_installed_identity
from ..errors import BuildError

REBUILD = "rebuild"
NO_REBUILD = "no_rebuild"
NO_IMPACT = "no_impact"
KINDS = (REBUILD, NO_REBUILD, NO_IMPACT)

#: How a command line spells each kind.
FLAGS = {REBUILD: "--rebuild", NO_REBUILD: "--no-rebuild", NO_IMPACT: "--no-impact"}


@dataclass(frozen=True)
class SelectionEntry:
    """One ``rebuild``, ``no_rebuild`` or ``no_impact`` pattern in a build
    selection file."""

    kind: str
    pattern: str


@dataclass(frozen=True)
class BuildSelectionFile:
    """The ``rebuild``, ``no_rebuild`` and ``no_impact`` lists of a build
    selection file.

    ``source`` says where it was read, for messages.
    """

    entries: tuple[SelectionEntry, ...]
    source: str | None = None

    def to_mapping(self) -> dict:
        return {
            kind: [entry.pattern for entry in self.entries if entry.kind == kind]
            for kind in KINDS
        }


def read_build_selection(value) -> BuildSelectionFile:
    """Read a build selection file from a YAML file path, or from a mapping
    already loaded.

    The file gives at least one ``rebuild``, ``no_rebuild`` or ``no_impact``
    pattern, as lists;
    anything else in it is an error.
    """

    if isinstance(value, BuildSelectionFile):
        return value
    source = None
    if isinstance(value, (str, Path)):
        import yaml

        path = Path(value)
        source = str(path)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise BuildError(f"build selection {source} does not exist") from None
        except OSError as exc:
            raise BuildError(
                f"build selection {source} cannot be read: {exc}"
            ) from None
        try:
            value = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise BuildError(
                f"build selection {source} is not valid YAML: {exc}"
            ) from None
    where = f"build selection {source}" if source else "build selection"
    if not isinstance(value, Mapping):
        raise BuildError(
            f"{where} must be a mapping of rebuild, no_rebuild and no_impact lists"
        )
    unknown = sorted(str(key) for key in value if key not in KINDS)
    if unknown:
        raise BuildError(
            f"{where} has unknown keys: {', '.join(unknown)}. A build selection holds "
            "rebuild, no_rebuild and no_impact lists"
        )
    entries = []
    for kind in KINDS:
        patterns = value.get(kind)
        if patterns is None:
            continue
        if isinstance(patterns, str) or not isinstance(patterns, list):
            raise BuildError(f"{where} {kind} must be a list of regular expressions")
        seen = set()
        for pattern in patterns:
            if pattern in seen:
                raise BuildError(f"{where} lists {kind} {pattern!r} twice")
            seen.add(pattern)
            entries.append(
                SelectionEntry(kind, _pattern(pattern, kind=kind, where=where))
            )
    if not entries:
        raise BuildError(f"{where} names nothing in rebuild, no_rebuild or no_impact")
    return BuildSelectionFile(tuple(entries), source)


def _pattern(value, *, kind: str, where: str) -> str:
    if not isinstance(value, str):
        raise BuildError(f"{where} {kind} entries must be text, not {value!r}")
    if value != value.strip():
        raise BuildError(f"{where} {kind} {value!r} has surrounding spaces")
    return value


@dataclass(frozen=True)
class BuildRequest:
    """Command-line instructions and an optional build selection file, before
    resolution."""

    rebuild: tuple[str, ...] = ()
    no_rebuild: tuple[str, ...] = ()
    no_impact: tuple[str, ...] = ()
    selection_file: BuildSelectionFile | None = None

    def __post_init__(self) -> None:
        """Every pattern, from the flags or the build selection file, is validated
        once, here."""

        from ..selection import name_patterns

        listed = () if self.selection_file is None else self.selection_file.entries
        name_patterns(
            (
                *self.rebuild,
                *self.no_rebuild,
                *self.no_impact,
                *(entry.pattern for entry in listed),
            ),
            error=BuildError,
        )

    @classmethod
    def of(
        cls, *, rebuild=None, no_rebuild=None, no_impact=None, build_selection=None
    ) -> "BuildRequest":
        return cls(
            rebuild=_patterns(rebuild),
            no_rebuild=_patterns(no_rebuild),
            no_impact=_patterns(no_impact),
            selection_file=None
            if build_selection is None
            else read_build_selection(build_selection),
        )

    @property
    def empty(self) -> bool:
        return (
            not self.rebuild
            and not self.no_rebuild
            and not self.no_impact
            and self.selection_file is None
        )


def _patterns(values) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, str):
        return (values.strip(),)
    return tuple(str(value).strip() for value in values)


# --- resolution ---------------------------------------------------------------


@dataclass(frozen=True)
class Directive:
    """One instruction a Build acts on, with the objects it names.

    ``from_selection_file`` is true when a build selection file gave it, false
    for a command-line flag or keyword.
    """

    kind: str
    pattern: str
    objects: tuple[WeaverDocumentId, ...]
    from_selection_file: bool = False

    @property
    def label(self) -> str:
        """How a person reads where the instruction came from."""

        if self.from_selection_file:
            return f"{self.kind} in build selection"
        return FLAGS[self.kind]

    def to_mapping(self) -> dict:
        return {
            "kind": self.kind,
            "pattern": self.pattern,
            "from_selection_file": self.from_selection_file,
            "objects": [str(identity) for identity in self.objects],
        }

    @classmethod
    def from_mapping(cls, mapping) -> "Directive":
        return cls(
            kind=mapping["kind"],
            pattern=mapping["pattern"],
            from_selection_file=bool(mapping.get("from_selection_file")),
            objects=tuple(
                parse_installed_identity(value) for value in mapping.get("objects", ())
            ),
        )


@dataclass(frozen=True)
class BuildDirectives:
    """Every instruction a Build was given, resolved against its items.

    ``rebuild`` and ``no_rebuild`` naming one object contradict each other,
    one resetting its data and the other keeping it, and are refused here,
    before any work.
    """

    directives: tuple[Directive, ...] = ()

    def __post_init__(self) -> None:
        both = sorted(self.rebuild & self.no_rebuild, key=str)
        if both:
            lines = "\n".join(
                f"  {identity}: {self.label(identity, REBUILD)} resets its data "
                f"and {self.label(identity, NO_REBUILD)} keeps it"
                for identity in both
            )
            raise BuildError(
                f"rebuild and no_rebuild both name these objects:\n{lines}\n"
                "Name each in one of them only."
            )

    @property
    def rebuild(self) -> frozenset[WeaverDocumentId]:
        return self._named(REBUILD)

    @property
    def no_rebuild(self) -> frozenset[WeaverDocumentId]:
        return self._named(NO_REBUILD)

    @property
    def no_impact(self) -> frozenset[WeaverDocumentId]:
        return self._named(NO_IMPACT)

    def _named(self, kind: str) -> frozenset[WeaverDocumentId]:
        return frozenset(
            identity
            for directive in self.directives
            if directive.kind == kind
            for identity in directive.objects
        )

    def label(self, identity, kind: str) -> str | None:
        """Where the first instruction naming ``identity`` came from."""

        return next(
            (
                directive.label
                for directive in self.directives
                if directive.kind == kind and identity in directive.objects
            ),
            None,
        )

    def to_mapping(self) -> dict:
        return {"directives": [directive.to_mapping() for directive in self.directives]}

    @classmethod
    def from_mapping(cls, mapping) -> "BuildDirectives":
        if not mapping:
            return cls()
        return cls(
            directives=tuple(
                Directive.from_mapping(one) for one in mapping.get("directives", ())
            )
        )


def directive_candidates(repository, by_item) -> tuple[WeaverDocumentId, ...]:
    """The objects the directives can name in the selected items.

    Tables, Views, Folders and shortcuts a project declares, and its Python
    ``lib/`` helpers. Weaver's own catalogue and its ``_`` schema are never
    offered, nor are validations, semantic models and Reports, which every
    Build already deploys.
    """

    from ..catalogue.builtin import BUILTIN_ITEM
    from ..declaration.metadata import FOLDER, TABLE, VIEW
    from ..etl import ETL_SCHEMA, helper_path, runtime_artefacts

    def offered(identity) -> bool:
        object_id = getattr(identity, "object_id", None)
        return (
            identity.item in by_item
            and identity.item != BUILTIN_ITEM
            and object_id is not None
            and object_id.schema != ETL_SCHEMA
        )

    documents = {
        identity
        for identity, source in repository.source_documents.items()
        if offered(identity)
        and not source.is_validation
        and source.kind in (TABLE, VIEW, FOLDER)
    }
    pointers = {
        declaration.destination
        for declaration in repository.shortcuts
        if offered(declaration.destination)
    } | {
        shortcut.destination
        for shortcut in repository.logical_shortcuts
        if offered(shortcut.destination)
    }
    helpers = {
        artefact.identity
        for artefact in runtime_artefacts(repository)
        if artefact.identity.item in by_item
        and artefact.identity.item != BUILTIN_ITEM
        and helper_path(artefact.identity) is not None
    }
    return tuple(sorted(documents | pointers | helpers, key=str))


def object_key(identity) -> str:
    """The area-qualified name a pattern matches: ``Tables/Sales.Customer``.

    A helper's is its path within its item: ``lib/dates.py``.
    """

    from ..catalogue.claims import catalogue_columns
    from ..etl import helper_path

    helper = helper_path(identity)
    if helper is not None:
        return helper
    schema, name = catalogue_columns(identity)
    return f"{schema}.{name}"


def full_name(identity) -> str:
    """The name with its item: ``Lakehouse/Sales/lib/dates.py`` for a helper."""

    from ..etl import helper_path

    helper = helper_path(identity)
    if helper is not None:
        return f"{identity.item}/{helper}"
    return str(identity)


def _shorter(identity) -> tuple[str, ...]:
    from ..etl import helper_path

    helper = helper_path(identity)
    if helper is not None:
        return (helper,)
    return (object_key(identity), identity.object_id.qualified)


def match(
    pattern_text: str,
    candidates: tuple[WeaverDocumentId, ...],
    *,
    described: str,
) -> tuple[WeaverDocumentId, ...]:
    """The candidates one pattern names, refusing a pattern that names none.

    ``described`` names the instruction in the error, such as ``--rebuild``.
    """

    from ..selection import known_names, matching_objects, name_patterns

    ((text, pattern),) = name_patterns((pattern_text,), error=BuildError)
    found = matching_objects(
        pattern,
        candidates,
        full=full_name,
        shorter=_shorter,
        ambiguous=lambda names: BuildError(
            f"{described} '{text}' names more than one object: {', '.join(names)}. "
            "Choose one of these names, or write a pattern over full names"
        ),
    )
    if not found:
        known = known_names(
            text,
            (object_key(identity) for identity in candidates),
            listing="the JSON of a build dry run",
            where="in the selected items",
        )
        raise BuildError(
            f"no object in the selected items matches {described} '{text}'. {known}"
        )
    return tuple(sorted(set(found), key=str))


def resolve(
    request: BuildRequest | None,
    *,
    repository,
    by_item,
) -> BuildDirectives:
    """Resolve a request against the selected items, refusing a pattern that
    names nothing there."""

    if request is None or request.empty:
        return BuildDirectives()
    candidates = directive_candidates(repository, by_item)
    directives = [
        Directive(kind, text, match(text, candidates, described=FLAGS[kind]))
        for kind in KINDS
        for text in getattr(request, kind)
    ]
    if request.selection_file is not None:
        directives.extend(
            Directive(
                entry.kind,
                entry.pattern,
                match(
                    entry.pattern,
                    candidates,
                    described=f"{entry.kind} in build selection",
                ),
                from_selection_file=True,
            )
            for entry in request.selection_file.entries
        )
    return BuildDirectives(tuple(directives))


__all__ = [
    "BuildDirectives",
    "BuildSelectionFile",
    "BuildRequest",
    "Directive",
    "SelectionEntry",
    "read_build_selection",
    "resolve",
]
