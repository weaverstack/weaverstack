"""Update a Table in place: keep its data, bring the rest up to its document.

A changed Table or Folder that a ``no_impact`` instruction alone names keeps
its rows, Delta history, Bookmark and LoadStatus. Build republishes its
Registry row and catalogue entries, and redeploys its load procedure or module,
as it does for any changed runtime artefact. Nothing drops or creates it.

That is only sound while the installed object still matches the new document.
A shape change needs a recreate, so it is refused in two places:

- before any work, where the plan can prove it from the catalogue and the
  target inventory: another kind of object, or a changed primary key, Not null
  list or identity column, all of which decide nullability or identity;
- where the shape is known, in Fabric, by a check that runs before
  everything else in the plan, decertification included. It derives the shape
  the document would create, by the same code a create runs, compares it with
  the installed object, and fails naming the difference. Every other action
  waits on it, so a refused check leaves the estate, the catalogue and every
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

from ..declaration.metadata import FOLDER, TABLE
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


def refuse_shape_changes(repository, catalogue, selection, inventories) -> None:
    """Refuse, before any work, an in-place update the plan can see is a recreate.

    A Folder has no shape. A Table must still be a Table, and its primary key,
    Not null list and identity column, recorded in ``_.TableDictionary``, must
    be unchanged; anything else about its shape is checked where it is known.
    A shape a query infers must not read anything this Build rebuilds.
    """

    from ..catalogue.claims import catalogue_columns
    from ..catalogue.projection import project_item_catalogue
    from ..catalogue.tables import TABLE_DICTIONARY
    from .incremental import shortcut_destinations
    from .policy import NO_IMPACT

    refused = []
    graph = repository.dependency_graph
    rebuilt = {
        str(identity)
        for identity in (*selection.selected_for_drop, *selection.impact.new)
    }
    pointers = shortcut_destinations(repository)
    for identity in selection.in_place:
        source = repository.source_documents.get(identity)
        installed = inventories[identity.item].physical_type(identity)
        wanted = new_kind(source, pointer=identity in pointers)
        label = selection.directives.label(identity, NO_IMPACT)
        if installed != wanted:
            refused.append(
                (
                    identity,
                    label,
                    f"it is installed as a {installed} and would become a {wanted}",
                )
            )
            continue
        if source.kind != TABLE:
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


def new_kind(source, *, pointer: bool) -> str:
    """What the new document makes of an object: a pointer, folder, view or table."""

    from ..declaration.metadata import VIEW

    if pointer or source is None:
        return "shortcut"
    if source.kind == FOLDER:
        return "folder"
    return "view" if source.kind == VIEW else "table"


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
            and repository.source_documents[identity].kind == TABLE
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


def in_place_effects(selection, *, target_by_item, inventories):
    """Each in-place Table or Folder, updated with its data kept."""

    from ..dry_run import UPDATED
    from .effects import CONTENT_KEPT, PlannedEffect

    effects = []
    for identity in selection.in_place:
        target = target_by_item.get(identity.item)
        if target is None:
            continue
        kind = inventories[identity.item].physical_type(identity) or (
            "folder" if identity.is_files else "table"
        )
        effects.append(
            PlannedEffect(
                target.id,
                UPDATED,
                kind,
                identity.object_id.qualified,
                CONTENT_KEPT,
                reason=selection.cause(identity),
            )
        )
    return tuple(effects)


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
    selection, *, registered, mirrored, inventories, target_by_item, effects, changes
) -> None:
    """Fail, before any work, a plan that drops data ``no_impact`` alone keeps.

    An object ``no_impact`` names and ``rebuild`` does not keeps its data,
    whatever path the planner took. Every installed table or folder holding
    its own data is checked against the plan's effects and the physical
    changes its actions declare; one dropped or removed is a defect in
    Weaver, never a plan to carry out.
    """

    from ..dry_run import DROPPED_DATA, PRUNED
    from .effects import DATA_LOST
    from .incremental import installed_as_pointer

    named = set(selection.directives.no_impact) - set(selection.directives.rebuild)
    kept = {}
    for identity in named:
        inventory = inventories.get(identity.item)
        target = target_by_item.get(identity.item)
        if inventory is None or target is None:
            continue
        installed = inventory.physical_type(identity)
        if installed not in ("table", "folder") or installed_as_pointer(
            registered, set(mirrored), identity
        ):
            continue
        kept[(target.id, installed, identity.object_id.qualified.casefold())] = identity
    if not kept:
        return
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
            if change.effect != "remove" or change.object_kind not in (
                "table",
                "folder",
            ):
                continue
            found = kept.get((target_id, change.object_kind, change.name.casefold()))
            if found is not None:
                lost.add(found)
    if lost:
        raise BuildError(
            "Weaver planned to drop the data of objects named only in no_impact, "
            "which keeps their data. This is a defect in Weaver; nothing was "
            "changed: " + ", ".join(sorted(map(str, lost)))
        )
