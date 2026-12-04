"""What a Build is asked to rebuild, and where its impact stops.

A Build rebuilds what changed and, by impact, every installed object that reads
it. A :class:`BuildRequest` adds two kinds of instruction, each a regular
expression over object names in the selected items. ``rebuild`` drops and
rebuilds the objects it names though nothing changed, and naming a Prohibit
rebuild object there is what overrides its protection. ``no_impact`` stops
impact at the objects it names: one impact reaches is kept as installed, and
impact goes no further through it.

Instructions come from the command line, which leaves no record, and from a
build policy file, which carries an id. The catalogue records each policy entry
a Build applied in ``_.BuildPolicy``, so the same file passed to every
deployment applies once per catalogue. Resolution is pure: it reads the
repository, the selected items and the recorded rows, and the planner freezes
its result into the plan.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, Mapping

from ..catalogue.tables import (
    BUILD_POLICY,
    POLICY_NO_IMPACT,
    POLICY_REBUILD,
    SCOPE_ITEM_NAME,
    SCOPE_ITEM_TYPE,
)
from ..declaration.model import WeaverDocumentId, parse_installed_identity
from ..errors import BuildError

REBUILD = POLICY_REBUILD
NO_IMPACT = POLICY_NO_IMPACT
KINDS = (REBUILD, NO_IMPACT)

#: How a command line spells each kind.
FLAGS = {REBUILD: "--rebuild", NO_IMPACT: "--no-impact"}

#: What a policy file may say, and nothing else.
POLICY_KEYS = ("id", REBUILD, NO_IMPACT)

#: The widths ``_.BuildPolicy`` stores them in.
ID_LIMIT = 128
PATTERN_LIMIT = 1000


@dataclass(frozen=True)
class PolicyEntry:
    """One ``rebuild`` or ``no_impact`` pattern in a policy file."""

    kind: str
    pattern: str


@dataclass(frozen=True)
class BuildPolicy:
    """A per-deployment policy file, identified by its ``id``.

    ``source`` says where it was read, for messages.
    """

    id: str
    entries: tuple[PolicyEntry, ...]
    source: str | None = None

    @property
    def signature(self) -> str:
        """Content hash of the entries, in any order.

        The id identifies the policy; the signature only proves that a recorded
        id still has the entries it was applied with.
        """

        content = {
            kind: sorted(entry.pattern for entry in self.entries if entry.kind == kind)
            for kind in KINDS
        }
        encoded = json.dumps(content, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def to_mapping(self) -> dict:
        return {
            "id": self.id,
            **{
                kind: [entry.pattern for entry in self.entries if entry.kind == kind]
                for kind in KINDS
            },
        }


def read_build_policy(value) -> BuildPolicy:
    """Read a policy from a YAML file path or from a mapping already loaded.

    The file names an ``id`` and at least one ``rebuild`` or ``no_impact``
    pattern; anything else in it is an error.
    """

    if isinstance(value, BuildPolicy):
        return value
    source = None
    if isinstance(value, (str, Path)):
        import yaml

        path = Path(value)
        source = str(path)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise BuildError(f"build policy {source} does not exist") from None
        except OSError as exc:
            raise BuildError(f"build policy {source} cannot be read: {exc}") from None
        try:
            value = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise BuildError(
                f"build policy {source} is not valid YAML: {exc}"
            ) from None
    where = f"build policy {source}" if source else "build policy"
    if not isinstance(value, Mapping):
        raise BuildError(
            f"{where} must be a mapping with an id and rebuild or no_impact lists"
        )
    unknown = sorted(str(key) for key in value if key not in POLICY_KEYS)
    if unknown:
        raise BuildError(
            f"{where} has unknown keys: {', '.join(unknown)}. A policy holds id, "
            "rebuild and no_impact"
        )
    identity = value.get("id")
    if not isinstance(identity, str) or not identity.strip():
        raise BuildError(
            f"{where} needs an id: the name this deployment is recorded by"
        )
    if identity != identity.strip() or len(identity) > ID_LIMIT:
        raise BuildError(
            f"{where} id {identity!r} must have no surrounding spaces and at most "
            f"{ID_LIMIT} characters"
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
            entries.append(PolicyEntry(kind, _pattern(pattern, kind=kind, where=where)))
            if pattern in seen:
                raise BuildError(f"{where} lists {kind} {pattern!r} twice")
            seen.add(pattern)
    if not entries:
        raise BuildError(
            f"{where} {identity} names nothing to rebuild and no impact to stop"
        )
    return BuildPolicy(identity, tuple(entries), source)


def _pattern(value, *, kind: str, where: str) -> str:
    from ..selection import name_patterns

    if not isinstance(value, str):
        raise BuildError(f"{where} {kind} entries must be text, not {value!r}")
    if value != value.strip():
        raise BuildError(f"{where} {kind} {value!r} has surrounding spaces")
    if len(value) > PATTERN_LIMIT:
        raise BuildError(
            f"{where} {kind} entries hold at most {PATTERN_LIMIT} characters"
        )
    name_patterns((value,), error=BuildError)
    return value


@dataclass(frozen=True)
class BuildRequest:
    """Command-line instructions and an optional policy, before resolution."""

    rebuild: tuple[str, ...] = ()
    no_impact: tuple[str, ...] = ()
    policy: BuildPolicy | None = None

    def __post_init__(self) -> None:
        from ..selection import name_patterns

        for kind in KINDS:
            name_patterns(getattr(self, kind), error=BuildError)

    @classmethod
    def of(cls, *, rebuild=None, no_impact=None, build_policy=None) -> "BuildRequest":
        return cls(
            rebuild=_patterns(rebuild),
            no_impact=_patterns(no_impact),
            policy=None if build_policy is None else read_build_policy(build_policy),
        )

    @property
    def empty(self) -> bool:
        return not self.rebuild and not self.no_impact and self.policy is None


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

    ``policy`` is the id of the policy file that gave it, or ``None`` for a
    command-line flag. An entry already recorded has ``applied`` set, names the
    objects it was applied to, and does nothing in this Build.
    """

    kind: str
    pattern: str
    objects: tuple[WeaverDocumentId, ...]
    policy: str | None = None
    applied: datetime | None = None

    @property
    def pending(self) -> bool:
        return self.applied is None

    @property
    def label(self) -> str:
        """How a person reads where the instruction came from."""

        if self.policy is None:
            return FLAGS[self.kind]
        return f"{self.kind} in policy {self.policy}"

    def to_mapping(self) -> dict:
        return {
            "kind": self.kind,
            "pattern": self.pattern,
            "policy": self.policy,
            "objects": [str(identity) for identity in self.objects],
            "applied": None if self.applied is None else self.applied.isoformat(),
        }

    @classmethod
    def from_mapping(cls, mapping) -> "Directive":
        applied = mapping.get("applied")
        return cls(
            kind=mapping["kind"],
            pattern=mapping["pattern"],
            policy=mapping.get("policy"),
            objects=tuple(
                parse_installed_identity(value) for value in mapping.get("objects", ())
            ),
            applied=None if applied is None else datetime.fromisoformat(applied),
        )


@dataclass(frozen=True)
class BuildDirectives:
    """Every instruction a Build was given, resolved against its items."""

    directives: tuple[Directive, ...] = ()
    policy_id: str | None = None
    policy_signature: str | None = None

    @property
    def rebuild(self) -> frozenset[WeaverDocumentId]:
        return self._pending(REBUILD)

    @property
    def no_impact(self) -> frozenset[WeaverDocumentId]:
        return self._pending(NO_IMPACT)

    def _pending(self, kind: str) -> frozenset[WeaverDocumentId]:
        return frozenset(
            identity
            for directive in self.directives
            if directive.kind == kind and directive.pending
            for identity in directive.objects
        )

    def label(self, identity, kind: str) -> str | None:
        """Where the first pending instruction naming ``identity`` came from."""

        return next(
            (
                directive.label
                for directive in self.directives
                if directive.kind == kind
                and directive.pending
                and identity in directive.objects
            ),
            None,
        )

    @property
    def recorded(self) -> tuple[Directive, ...]:
        """The pending policy entries a successful Build records."""

        return tuple(
            directive
            for directive in self.directives
            if directive.policy is not None and directive.pending
        )

    def to_mapping(self) -> dict:
        return {
            "policy_id": self.policy_id,
            "policy_signature": self.policy_signature,
            "directives": [directive.to_mapping() for directive in self.directives],
        }

    @classmethod
    def from_mapping(cls, mapping) -> "BuildDirectives":
        if not mapping:
            return cls()
        return cls(
            directives=tuple(
                Directive.from_mapping(one) for one in mapping.get("directives", ())
            ),
            policy_id=mapping.get("policy_id"),
            policy_signature=mapping.get("policy_signature"),
        )


def policy_candidates(repository, by_item) -> tuple[WeaverDocumentId, ...]:
    """The objects ``rebuild`` and ``no_impact`` can name in the selected items.

    Tables, Views, Folders and shortcuts a project declares. Weaver's own
    catalogue and its ``_`` schema are never offered, nor are validations,
    semantic models and Reports, which every Build already deploys.
    """

    from ..catalogue.builtin import BUILTIN_ITEM
    from ..declaration.metadata import FOLDER, TABLE, VIEW
    from ..etl import ETL_SCHEMA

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
    return tuple(sorted(documents | pointers, key=str))


def object_key(identity) -> str:
    """The area-qualified name a pattern matches: ``Tables/Sales.Customer``."""

    from ..catalogue.claims import catalogue_columns

    schema, name = catalogue_columns(identity)
    return f"{schema}.{name}"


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
        key=object_key,
        bare=lambda identity: identity.object_id.qualified,
        item=lambda identity: identity.item,
        ambiguous=lambda keys: BuildError(
            f"{described} '{text}' names more than one object: {', '.join(keys)}. "
            "Choose an area-qualified name"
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
    applied: Iterable[Mapping] = (),
) -> BuildDirectives:
    """Resolve a request against the selected items and the recorded entries.

    ``applied`` holds the ``_.BuildPolicy`` rows of the request's policy id. An
    entry recorded there is already applied and names nothing new. The same id
    recorded with other entries is refused, before any work.
    """

    if request is None or request.empty:
        return BuildDirectives()
    candidates = policy_candidates(repository, by_item)
    directives = [
        Directive(kind, text, match(text, candidates, described=FLAGS[kind]))
        for kind in KINDS
        for text in getattr(request, kind)
    ]
    policy = request.policy
    if policy is None:
        return BuildDirectives(tuple(directives))
    recorded = recorded_entries(policy, applied)
    for entry in policy.entries:
        found = recorded.get((entry.kind, entry.pattern))
        if found is not None:
            at, objects = found
            directives.append(
                Directive(entry.kind, entry.pattern, objects, policy.id, applied=at)
            )
            continue
        directives.append(
            Directive(
                entry.kind,
                entry.pattern,
                match(
                    entry.pattern,
                    candidates,
                    described=f"{entry.kind} in build policy {policy.id}",
                ),
                policy.id,
            )
        )
    return BuildDirectives(tuple(directives), policy.id, policy.signature)


def recorded_entries(policy: BuildPolicy, rows: Iterable[Mapping]) -> dict:
    """Each recorded entry of ``policy``: when it was applied, and to what.

    Rows recorded under another signature mean the file changed after the id
    was applied, which is refused.
    """

    rows = [row for row in rows if row.get("policy_id") == policy.id]
    signatures = {row.get("policy_signature") for row in rows}
    if rows and signatures != {policy.signature}:
        raise BuildError(
            f"build policy {policy.id} was applied to this catalogue with "
            "different entries. A policy cannot change once applied; give the "
            "changed policy a new id"
        )
    found: dict[tuple[str, str], tuple[datetime | None, list]] = {}
    for row in rows:
        key = (str(row.get("entry_kind")), str(row.get("entry_pattern")))
        at, objects = found.get(key, (None, []))
        when = _instant(row.get("applied_datetime"))
        if at is None or (when is not None and when < at):
            at = when
        objects.append(_row_identity(row))
        found[key] = (at, objects)
    return {
        key: (at, tuple(sorted(set(objects), key=str)))
        for key, (at, objects) in found.items()
    }


def _instant(value) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _row_identity(row: Mapping) -> WeaverDocumentId:
    from ..catalogue.state import _row_identity as registry_identity
    from ..declaration.model import WeaverItemId

    item = WeaverItemId(str(row[SCOPE_ITEM_TYPE]), str(row[SCOPE_ITEM_NAME]))
    return registry_identity(item, row, "table")


def read_applied(connection, policy: BuildPolicy | None) -> tuple[Mapping, ...]:
    """The ``_.BuildPolicy`` rows recorded under ``policy``'s id.

    A catalogue older than the table holds none.
    """

    if policy is None:
        return ()
    from ..catalogue.reader import read_table
    from ..catalogue.tsql import identifier, literal

    column = identifier(BUILD_POLICY.public_name_of("policy_id"))
    return read_table(
        connection, BUILD_POLICY, predicate=f"{column} = {literal(policy.id)}"
    )


def record_rows(directive: Directive, *, signature: str) -> tuple[dict, ...]:
    """The ``_.BuildPolicy`` rows that record one applied entry.

    The datetime and workflow are filled in when the plan is installed.
    """

    from ..catalogue.claims import catalogue_columns
    from ..tokens import BUILD_DATETIME_TOKEN, WORKFLOW_ID_TOKEN

    rows = []
    for identity in directive.objects:
        schema, name = catalogue_columns(identity)
        rows.append(
            {
                "policy_id": directive.policy,
                "entry_kind": directive.kind,
                "entry_pattern": directive.pattern,
                SCOPE_ITEM_TYPE: identity.item.item_type,
                SCOPE_ITEM_NAME: identity.item.item_name,
                "schema_name": schema,
                "object_name": name,
                "policy_signature": signature,
                "applied_datetime": BUILD_DATETIME_TOKEN,
                "workflow_id": WORKFLOW_ID_TOKEN,
            }
        )
    return tuple(rows)


__all__ = [
    "BuildDirectives",
    "BuildPolicy",
    "BuildRequest",
    "Directive",
    "PolicyEntry",
    "read_build_policy",
    "resolve",
]
