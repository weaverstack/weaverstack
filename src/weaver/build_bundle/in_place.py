"""Update an object in place under ``no_impact``, and refuse what cannot be.

An installed object that ``no_impact`` alone governs (changed, not named in
``rebuild``, and reached by no other impact) keeps its data: a Table's or
Folder's rows, Delta history, Bookmark and LoadStatus, and a View's definition.
Its load procedure or module, owned validations, Registry row and catalogue
entries move to its document, and its build datetime stays. Nothing drops or
creates it. :func:`~weaver.build_bundle.incremental.outcome` decides that.

That is only sound while the installed object still matches its document, so
two things refuse the Build before any work:

- :func:`refuse_ineligible`: the object is installed but its ``_.Registry`` row
  is missing, or the row's kind (``object_type`` and ``object_role``) differs
  from what the document declares or from what is installed. A mirror is
  physically a shortcut or wrapper View over its source, so for it only the
  document and the Registry are compared.
- A shape change, which needs a recreate. Where the plan can prove it from
  the catalogue (a changed primary key, Not null list or identity column),
  :func:`refuse_shape_changes` refuses it while planning. Where only Fabric
  knows the shape, a check runs before everything else in the plan,
  decertification included (:func:`verify_stage`). It derives the shape the
  document would create, by the same code a create runs, compares it with the
  installed object, and fails naming the difference. Every other action waits
  on it, so a refused check leaves the estate, the catalogue and every
  certification as they were.

Because the check runs first, it reads the objects a Table's query reads as
they are installed. A Table whose shape a query infers is therefore refused
before any work when this Build also rebuilds something that query reads:
build that first, then update the Table in place.

A Delta Table's check compares column names, order and types, partitioning
and the Delta protocol minima. It does not compare a column's nullability:
``DESCRIBE TABLE`` does not report it. What decides nullability in a Delta
Table Weaver creates is its primary key and Not null list, which the plan
compares from ``_.TableDictionary`` before any work. A Warehouse table's
check creates the table the document would create in Weaver's ``_`` schema,
compares each column's name, order, type, maximum length, precision, scale,
nullability, identity and collation in ``sys.columns``, and drops it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from ..catalogue.tables import ROLE_DATA, ROLE_SHORTCUT
from ..declaration.metadata import FOLDER, TABLE, VIEW
from ..errors import BuildError
from .dependencies import PREPARED
from .documents import _slug
from .models import BuildBatch, InstallAction
from .payloads import sha256_hex
from .stages import BUILD, PlannedStage

VERIFY_TABLE = "verify_table"

#: Every in-place shape check has passed. Every root of the plan needs it.
VERIFIED = "in-place:verified"

#: Weaver's own error number for a Warehouse table whose shape differs.
SHAPE_ERROR = 51007

#: What a person adds or removes when a shape change is refused.
REMEDY = (
    "Add it to rebuild to drop and rebuild it without impacting its readers, "
    "or remove it from no_impact"
)

_DICTIONARY_SHAPE = (
    ("primary_key", "primary key"),
    ("not_null_columns", "Not null columns"),
    ("identity_column", "identity column"),
)


# --- the Registry must agree with the document and the installed object ---------

MISMATCH = "registry type and declared type mismatch, cannot use no-impact"

MISMATCH_REMEDY = (
    "For a real change of kind, use rebuild. To recover a missing or "
    "inconsistent Registry row, mark the object Prohibit rebuild and run an "
    "ordinary Build"
)


@dataclass(frozen=True)
class Kind:
    """What an object is, in the Registry's words: ``object_type`` and
    ``object_role``.

    ``role`` is ``None`` where what is installed cannot say what role the
    object plays: a Warehouse view is a view whether Weaver defined it or it
    is a pointer.
    """

    type: str
    role: str | None = None

    def matches(self, other: "Kind | None") -> bool:
        if other is None or self.type != other.type:
            return False
        return self.role is None or other.role is None or self.role == other.role

    def __str__(self) -> str:
        from ..catalogue.tables import OBJECT_ROLE_VOCABULARY, OBJECT_TYPE_VOCABULARY

        spelled = OBJECT_TYPE_VOCABULARY.get(self.type, self.type)
        if self.role is None:
            return spelled
        role = OBJECT_ROLE_VOCABULARY.get(self.role, self.role.capitalize())
        return f"{spelled} ({role})"


def eligible(
    declared: Kind,
    registered: Kind | None,
    installed: Kind | None,
    *,
    borrowed: bool = False,
) -> bool:
    """Whether the Registry records the kind the document declares and the
    kind that is installed.

    ``borrowed`` says ``_.Mirror`` records the object as mirrored. A mirror
    is physically a shortcut or wrapper View over its source, so what is
    installed is not considered.
    """

    if registered is None or declared != registered:
        return False
    return borrowed or registered.matches(installed)


def declared_kind(repository, identity, *, pointers, warehouse: bool) -> Kind | None:
    """The kind the document declares, as its Registry row would record it.

    A pointer is recorded as its destination's physical type: a Folder in
    Files, a View in a Warehouse and a Table in a Lakehouse. A ``lib/`` helper
    declares no kind: it is a runtime artefact.
    """

    if identity in pointers:
        if identity.is_files:
            return Kind("folder", ROLE_SHORTCUT)
        return Kind("view" if warehouse else "table", ROLE_SHORTCUT)
    source = repository.source_documents.get(identity)
    if source is None or source.is_validation:
        return None
    kind = {FOLDER: "folder", TABLE: "table", VIEW: "view"}.get(source.kind)
    return None if kind is None else Kind(kind, ROLE_DATA)


def registered_kind(registered, identity) -> Kind | None:
    """The kind its ``_.Registry`` row records. A borrowed object's row
    records what it is, like any other."""

    row = registered.get(identity)
    if row is None:
        return None
    return Kind(row.object_type, row.object_role)


def installed_kind(inventory, identity) -> Kind | None:
    """What stands at its address. A Lakehouse shortcut the inventory lists is
    a pointer; nothing else installed can say what role it plays."""

    if inventory is None:
        return None
    physical = inventory.physical_type(identity)
    if physical not in ("table", "view", "folder"):
        return None
    listed = {
        "table": inventory.shortcut_tables,
        "folder": inventory.shortcut_folders,
    }.get(physical, ())
    name = identity.object_id.qualified.casefold()
    pointer = name in {value.casefold() for value in listed}
    return Kind(physical, ROLE_SHORTCUT if pointer else None)


def refuse_ineligible(
    identities, *, repository, registered, inventories, mirrored, pointers, directives
) -> None:
    """Refuse the Build before any work when a Registry row disagrees.

    ``identities`` are the objects ``no_impact`` alone governs. Each whose
    Registry row is missing, or records another kind than the document
    declares or than is installed, is named with what each of the three says.
    """

    from .policy import NO_IMPACT

    def said(kind):
        return "nothing" if kind is None else f"a {kind}"

    lines = []
    for identity in sorted(set(identities), key=str):
        inventory = inventories.get(identity.item)
        declared = declared_kind(
            repository,
            identity,
            pointers=pointers,
            warehouse=getattr(inventory, "kind", None) == "warehouse",
        )
        if declared is None:
            continue
        recorded = registered_kind(registered, identity)
        installed = installed_kind(inventory, identity)
        if eligible(declared, recorded, installed, borrowed=identity in mirrored):
            continue
        lines.append(
            f"  {identity}, named in {directives.label(identity, NO_IMPACT)}: the "
            f"Registry records {'no row' if recorded is None else f'a {recorded}'}, "
            f"the document declares {said(declared)}, and {said(installed)} is "
            "installed"
        )
    if lines:
        raise BuildError(f"{MISMATCH}:\n" + "\n".join(lines) + f"\n{MISMATCH_REMEDY}.")


def refuse_shape_changes(repository, catalogue, selection, inventories) -> None:
    """Refuse, before any work, an in-place update the plan can see is a recreate.

    :func:`refuse_ineligible` has already proved each object in
    ``selection.in_place`` keeps its kind. Only a Table has a shape. Its
    primary key, Not null list and identity column, recorded in
    ``_.TableDictionary``, must be unchanged; anything else about its shape is
    checked where it is known. A shape a query infers must not read anything
    this Build rebuilds.
    """

    from ..catalogue.claims import catalogue_columns
    from ..catalogue.projection import project_item_catalogue
    from ..catalogue.tables import TABLE_DICTIONARY
    from .policy import NO_IMPACT

    refused = []
    graph = repository.dependency_graph
    rebuilt = {
        str(identity)
        for identity in (*selection.selected_for_drop, *selection.impact.new)
    }
    for identity in selection.in_place:
        source = repository.source_documents.get(identity)
        label = selection.directives.label(identity, NO_IMPACT)
        if source is None or source.kind != TABLE:
            continue
        if not source.document.has_declared_schema and graph is not None:
            read = sorted(set(graph.ancestors(str(identity))) & rebuilt)
            if read:
                refused.append(
                    (
                        identity,
                        label,
                        "its shape is inferred from a query over "
                        f"{', '.join(read)}, which this Build rebuilds. Build "
                        "that first, then update it in place",
                    )
                )
                continue
        schema, name = catalogue_columns(identity)

        def row_of(rows):
            return next(
                (
                    row
                    for row in rows
                    if row.get("schema_name") == schema
                    and row.get("object_name") == name
                ),
                None,
            )

        current = row_of(
            catalogue.rows.get(identity.item, {}).get(TABLE_DICTIONARY.name, ())
        )
        desired = row_of(
            project_item_catalogue(
                repository, item=identity.item, retained={identity}
            ).rows.get(TABLE_DICTIONARY.name, ())
        )
        if current is None or desired is None:
            refused.append(
                (
                    identity,
                    label,
                    "the catalogue holds no record of its installed shape",
                )
            )
            continue
        differences = [
            f"{described} {current.get(column) or 'none'} becomes "
            f"{desired.get(column) or 'none'}"
            for column, described in _DICTIONARY_SHAPE
            if (current.get(column) or None) != (desired.get(column) or None)
        ]
        if differences:
            refused.append((identity, label, "; ".join(differences)))
    if refused:
        lines = "\n".join(
            f"  {identity}, named in {label}: {difference}"
            for identity, label, difference in sorted(refused, key=lambda r: str(r[0]))
        )
        raise BuildError(
            "These objects cannot be updated in place, because the new document "
            "changes their physical shape and their data would be kept under a "
            f"definition it does not match:\n{lines}\n{REMEDY}."
        )


def verify_stage(repository, identities, *, item, target) -> PlannedStage | None:
    """The shape checks that run before anything else in the plan.

    Each needs nothing and provides :data:`VERIFIED` and ``PREPARED``. Every
    other root waits for both, so every other action in the plan, procedures
    and modules included, waits for every check and for decertification.
    """

    tables = sorted(
        (
            identity
            for identity in identities
            if identity.item == item
            and getattr(repository.source_documents.get(identity), "kind", None)
            == TABLE
        ),
        key=str,
    )
    if not tables:
        return None
    actions, payloads, provides, requires = [], {}, {}, {}
    for identity in tables:
        source = repository.source_documents[identity]
        slug = _slug(identity)
        if target.kind == "warehouse":
            content = warehouse_shape_check(source).encode("utf-8")
            executor, filename = "tsql", f"verify-{slug}.sql"
        else:
            ddl = source.create_ddl(destination=target.spark_target)
            instruction = json.loads(ddl.content)
            instruction["in_place"] = True
            # Only what the author declared: a default-only upgrade leaves an
            # installed Table on its existing protocol.
            instruction["declared_protocol_minima"] = {
                "minReaderVersion": source.document.declared_delta_min_reader_version,
                "minWriterVersion": source.document.declared_delta_min_writer_version,
            }
            content = (json.dumps(instruction, indent=2, sort_keys=True) + "\n").encode(
                "utf-8"
            )
            executor, filename = ddl.executor, f"verify-{slug}{ddl.extension}"
        action = InstallAction(
            id=f"verify-{slug}",
            kind=VERIFY_TABLE,
            resource_node_id=str(identity),
            executor=executor,
            payload=filename,
            payload_sha256=sha256_hex(content),
            source_path=getattr(source, "relative_path", None),
        )
        actions.append(action)
        payloads[filename] = content
        # Only the preparation keys: an action that needs this one alone would
        # skip every other check and decertification. Nothing here provides
        # the Table's object key, so its procedure or module waits on PREPARED
        # like every other root, and so on every check.
        provides[action.id] = (VERIFIED, PREPARED)
        requires[action.id] = ()
    return PlannedStage(
        phase=BUILD,
        index=0,
        slug="verify-in-place",
        description="check that tables updated in place keep their shape",
        payloads=payloads,
        batches=(
            BuildBatch(
                id=f"verify-{_slug(item)}", target_id=target.id, actions=tuple(actions)
            ),
        ),
        provides=provides,
        requires=requires,
    )


def scratch_table(document) -> str:
    """Where the Warehouse check creates the table the document would create.

    In Weaver's own ``_`` schema, beside the load procedures, so the check
    only ever drops a table Weaver made. The name hashes the object's, so it
    stays well inside T-SQL's 128-character limit however long that is.
    """

    from ..etl import ETL_SCHEMA

    digest = sha256_hex(document.qualified.casefold().encode("utf-8"))[:16]
    return f"{ETL_SCHEMA}.weaver_shape_{digest}"


def warehouse_shape_check(source) -> str:
    """A T-SQL script that fails when the document would create another shape.

    It creates the table the document would create in Weaver's ``_`` schema
    (:func:`scratch_table`), compares the two in ``sys.columns`` and drops it
    again.
    """

    from ..declaration.tsql_ddl import _quote_multipart, generate_tsql_table_script
    from ..etl import ETL_SCHEMA

    document = source.document
    scratch = scratch_table(document)
    quoted_scratch = _quote_multipart(scratch)
    quoted_target = _quote_multipart(document.qualified)
    create = generate_tsql_table_script(document, source.sql_body or "", target=scratch)

    def literal(value: str) -> str:
        return "N'" + value.replace("'", "''") + "'"

    def columns(quoted: str) -> str:
        return (
            "    select c.column_id, c.name, c.user_type_id,"
            " type_name(c.user_type_id) as type_name,\n"
            "        c.max_length, c.[precision], c.scale, c.is_nullable, c.is_identity,\n"
            "        c.collation_name\n"
            "    from sys.columns as c\n"
            f"    where c.[object_id] = object_id({literal(quoted)})"
        )

    def described(alias: str) -> str:
        return (
            f"case when {alias}.column_id is null then N'nothing' else concat("
            f"{alias}.name, N' ', {alias}.type_name, N'(', {alias}.max_length, N',', "
            f"{alias}.[precision], N',', {alias}.scale, N')', "
            f"case when {alias}.is_nullable = 1 then N' null' else N' not null' end, "
            f"case when {alias}.is_identity = 1 then N' identity' else N'' end, "
            f"coalesce(N' collate ' + {alias}.collation_name, N'')) end"
        )

    subject = literal(
        f"weaver: {document.qualified} cannot be updated in place, because the "
        "new document changes its shape: "
    )
    remedy = literal(f". {REMEDY}.")
    return f"""/* weaver generated in-place shape check. */
set nocount on;

if schema_id(N'{ETL_SCHEMA}') is null exec(N'create schema [{ETL_SCHEMA}]');

drop table if exists {quoted_scratch};

{create}

declare @weaver_shape_error nvarchar(max);

;with wanted as (
{columns(quoted_scratch)}
),
installed as (
{columns(quoted_target)}
)
select @weaver_shape_error = string_agg(
        convert(nvarchar(max), concat(
            N'column ', coalesce(w.column_id, i.column_id), N' is ',
            {described("i")}, N' and would be ', {described("w")}
        )),
        N'; '
    ) within group (order by coalesce(w.column_id, i.column_id))
from wanted as w
full outer join installed as i on i.column_id = w.column_id
where w.column_id is null
    or i.column_id is null
    or w.name <> i.name collate Latin1_General_BIN2
    or w.user_type_id <> i.user_type_id
    or w.max_length <> i.max_length
    or w.[precision] <> i.[precision]
    or w.scale <> i.scale
    or w.is_nullable <> i.is_nullable
    or w.is_identity <> i.is_identity
    or coalesce(w.collation_name, N'') <> coalesce(i.collation_name, N'')
        collate Latin1_General_BIN2;

drop table if exists {quoted_scratch};

if @weaver_shape_error is not null
begin
    declare @weaver_shape_message nvarchar(2048) = left(
        concat({subject}, @weaver_shape_error, {remedy}), 2048
    );
    throw {SHAPE_ERROR}, @weaver_shape_message, 1;
end;
"""


def describe_shape(rows) -> list[tuple[str, str]]:
    """``(name, type)`` of each column ``DESCRIBE TABLE`` lists, in order."""

    found = []
    for row in rows:
        name = row.get("col_name")
        if not name or str(name).startswith("#"):
            break
        found.append((str(name), str(row.get("data_type") or "")))
    return found


# Spellings Spark's type parser reads as the same type: ``real`` is FloatType,
# ``timestamp_ltz`` is TimestampType, ``dec`` and ``numeric`` are DecimalType.
# ``char(n)`` and ``varchar(n)`` are not here: on Delta, Spark keeps the length
# and enforces it on every write, so they differ from ``string``.
_SPARK_ALIASES = {"real": "float", "timestamp_ltz": "timestamp"}
_SPARK_DECIMAL = re.compile(r"(?:decimal|dec|numeric)(?:\((\d+)(?:,(\d+))?\))?")


def spark_type(value: str) -> str:
    """A Spark type in one spelling, so spellings Spark reads alike compare equal.

    ``decimal`` is ``decimal(10,0)`` and ``decimal(p)`` is ``decimal(p,0)``,
    as Spark defaults them. Element, key, value and field types of ``array``,
    ``map`` and ``struct`` are normalised the same way. A type that is
    genuinely different, ``varchar(n)`` against ``string`` included, keeps a
    different spelling.
    """

    from ..sessions.delta_profile import _delta_type

    compact = re.sub(r"\s*([<>(),:])\s*", r"\1", " ".join(value.lower().split()))
    try:
        return _spark_type(compact, _delta_type)
    except ValueError:
        return compact


def _spark_type(text: str, delta_type) -> str:
    for prefix in ("array<", "map<", "struct<"):
        if text.startswith(prefix) and text.endswith(">"):
            parts = _split_top_level(text[len(prefix) : -1])
            if prefix == "struct<":
                fields = []
                for part in parts:
                    name, colon, inner = part.partition(":")
                    if not colon:
                        raise ValueError(text)
                    fields.append(f"{name}:{_spark_type(inner, delta_type)}")
                return f"struct<{','.join(fields)}>"
            if len(parts) != (1 if prefix == "array<" else 2):
                raise ValueError(text)
            inner = ",".join(_spark_type(part, delta_type) for part in parts)
            return f"{prefix}{inner}>"
    if match := _SPARK_DECIMAL.fullmatch(text):
        precision, scale = match.groups()
        text = f"decimal({precision or 10},{scale or 0})"
    return delta_type(_SPARK_ALIASES.get(text, text))


def _split_top_level(text: str) -> list[str]:
    parts, depth, start = [], 0, 0
    for index, character in enumerate(text):
        if character in "<(":
            depth += 1
        elif character in ">)":
            depth -= 1
        elif character == "," and depth == 0:
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    return parts


def shape_differences(wanted, installed, detail, declared=None) -> list[str]:
    """How a Delta Table's installed shape differs from what its document creates.

    ``wanted`` is ``(name, type, not_null)`` per column, as a create would
    write them; ``installed`` is ``(name, type)`` per column, as ``DESCRIBE
    TABLE`` lists them; ``detail`` is the ``DESCRIBE DETAIL`` row, and
    ``declared`` the protocol minima the document declares.
    """

    differences = []
    for index in range(max(len(wanted), len(installed))):
        want = wanted[index] if index < len(wanted) else None
        have = installed[index] if index < len(installed) else None
        if want is None:
            differences.append(f"column {index + 1} {have[0]} {have[1]} would go")
        elif have is None:
            differences.append(f"column {index + 1} {want[0]} {want[1]} would be added")
        elif want[0] != have[0] or spark_type(want[1]) != spark_type(have[1]):
            differences.append(
                f"column {index + 1} is {have[0]} {have[1]} and would be "
                f"{want[0]} {want[1]}"
            )
    partitions = list(detail.get("partitionColumns") or ())
    if partitions:
        differences.append(
            f"it is partitioned by {', '.join(map(str, partitions))}, and the "
            "document partitions nothing"
        )
    for key in ("minReaderVersion", "minWriterVersion"):
        asked = (declared or {}).get(key)
        have = detail.get(key)
        if asked is not None and have is not None and int(have) < int(asked):
            differences.append(f"Delta {key} is {have} and would be {asked}")
    return differences


def refuse_data_loss(
    selection, *, inventories, target_by_item, effects, changes
) -> None:
    """Fail, before any work, a plan that drops data an in-place object keeps.

    Each Table or Folder in ``selection.in_place`` is checked against the
    plan's effects and the physical changes its actions declare; one dropped
    or removed is a defect in Weaver, never a plan to carry out.
    """

    from ..dry_run import DROPPED_DATA, PRUNED
    from .effects import DATA_LOST

    kept = {}
    for identity in selection.in_place:
        inventory = inventories.get(identity.item)
        target = target_by_item.get(identity.item)
        if inventory is None or target is None:
            continue
        installed = inventory.physical_type(identity)
        if installed in ("table", "folder"):
            kept[(target.id, installed, identity.object_id.qualified.casefold())] = (
                identity
            )
    lost = set()
    for effect in effects:
        if effect.consequence == DROPPED_DATA or (
            effect.consequence == PRUNED and DATA_LOST in (effect.detail or "")
        ):
            kind = "folder" if effect.kind == "folder" else "table"
            found = kept.get((effect.target_id, kind, effect.name.casefold()))
            if found is not None:
                lost.add(found)
    for target_id, listed in changes.items():
        for change in listed:
            if change.effect == "remove" and change.object_kind in ("table", "folder"):
                found = kept.get(
                    (target_id, change.object_kind, change.name.casefold())
                )
                if found is not None:
                    lost.add(found)
    if lost:
        raise BuildError(
            "Weaver planned to drop the data of objects it updates in place under "
            "no_impact, which keeps their data. This is a defect in Weaver; "
            "nothing was changed: " + ", ".join(sorted(map(str, lost)))
        )
