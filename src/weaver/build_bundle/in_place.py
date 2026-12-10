"""Refuse, before any work, what cannot be altered with its data kept.

An installed object that is altered with its data kept, by Prohibit rebuild or
``no_rebuild``, keeps a Table's or Folder's rows, Delta history and Bookmark;
a mirror is first copied in. Its load procedure or module, owned validations,
Registry row and catalogue entries move to its document, and it is set to
load. Nothing drops or creates it.
:func:`~weaver.build_bundle.selection.outcome` decides that.

Weaver never infers what kind of edit was made (R6), so the only refusals
compare something declared, before any work:

- The declared kind of an object altered with its data kept: it is installed
  as a Table or Folder, or for a mirror recorded as one, so its document must
  still declare one (:func:`refuse_shape_changes`).
- The declared shape of a Table altered with its data kept, whose document
  changed. Its primary key, Not null list and identity column, recorded in
  ``_.TableDictionary``, are compared while planning
  (:func:`refuse_shape_changes`). So is ``Track changes`` switched off: a
  tracked Table's kept data holds ended rows, which an untracked load would
  compare with. Its declared columns are compared with what is
  installed in a check that runs before everything else in the plan,
  decertification included (:func:`verify_stage`); for a mirror, what is
  installed is the source the copy would bring in. Every other action waits on
  it, so a refused check leaves the estate, the catalogue and every
  certification as they were.

The catalogue's own tables that only a Build writes are the exception
(:func:`reshaped`): their check brings the table to its document, because a
newer Weaver's column must reach a catalogue that holds every installation's
rows. That check waits for every check that only compares, and the planning
comparison of key and Not null list does not apply to them. A legacy
``_.Installation`` is not checked at all: its own upgrade step replaces it
(:func:`replaced_by_upgrade`).

A shape Weaver has no record of, and a shape a query infers, are not checked:
whoever keeps the object's data carries the risk, which surfaces at column
inference or at load.

``Track changes`` switched on is applied to the kept data (:func:`switched_on`),
because every row of an untracked Table is already a current row. Build
does nothing physical for it on either engine. Publication moves the
Table's ``Primary key`` row in ``_.KeyDictionary`` to its tracked key, and the
first tracked load gives a Warehouse table that constraint before it writes
(``_.[Reconcile keys]``).

A Delta Table's check compares column names, order and types, and the
declared Delta protocol minima. A document cannot declare partitioning, so
partitioning is not compared (R6). Nor is clustering, which is not a shape:
the Table's next load compares it with its ``_.KeyDictionary`` row and
changes it with the data kept. Nor is a column's nullability:
``DESCRIBE TABLE`` does not report it. What decides nullability
in a Delta Table Weaver creates is its primary key and Not null list, which
the plan compares from ``_.TableDictionary`` before any work. A Warehouse
table's check creates the declared table in Weaver's ``_`` schema, compares
each column's name, order, type, maximum length, precision, scale,
nullability, identity and collation in ``sys.columns``, and drops it.
"""

from __future__ import annotations

import json
import re

from ..declaration.metadata import FOLDER, TABLE, TRACK_CHANGES
from ..errors import BuildError
from .dependencies import PREPARED
from .documents import _slug
from .models import BuildBatch, InstallAction
from .payloads import sha256_hex
from .stages import BUILD, PlannedStage

VERIFY_TABLE = "verify_table"

#: Every shape check has passed. Every root of the plan needs it.
VERIFIED = "in-place:verified"

#: Provided by every check that only compares. A check that reshapes a
#: catalogue table requires it, so a Build one of them refuses changes nothing.
COMPARED = "in-place:compared"

#: Weaver's own error number for a Warehouse table whose shape differs.
SHAPE_ERROR = 51007

#: What a person adds or removes when a kind or shape change is refused.
REMEDY = (
    "To change its kind or shape, name it in rebuild, and not in no_rebuild, "
    "to reset its data; or keep its declared kind and shape"
)

#: What to do about a catalogue table this Weaver version cannot reshape.
CATALOGUE_REMEDY = (
    "Build with the Weaver version that wrote the catalogue, or repair the "
    "catalogue with authority over every installation"
)

_DICTIONARY_SHAPE = (
    ("primary_key", "primary key"),
    ("not_null_columns", "Not null columns"),
    ("identity_column", "identity column"),
)

#: The recorded flag for whether a Table tracks changes: true, or null.
_TRACK_CHANGES = "track_changes"

#: Why a kept Table cannot stop tracking changes.
ENDED_ROWS = "its data holds ended rows, which an untracked load would compare with"


def kept_by(repository, identity, directives) -> str:
    """What keeps ``identity``'s data, as a person reads it."""

    from .directives import NO_REBUILD
    from .selection import prohibits_rebuild

    if prohibits_rebuild(repository, identity):
        return "kept by Prohibit rebuild"
    return f"named in {directives.label(identity, NO_REBUILD)}"


def dictionary_row(catalogue, identity):
    """The ``_.TableDictionary`` row ``catalogue`` holds for ``identity``."""

    from ..catalogue.claims import catalogue_columns
    from ..catalogue.tables import TABLE_DICTIONARY

    return _row_of(
        catalogue.rows.get(identity.item, {}).get(TABLE_DICTIONARY.name, ()),
        *catalogue_columns(identity),
    )


def _row_of(rows, schema, name):
    return next(
        (
            row
            for row in rows
            if row.get("schema_name") == schema and row.get("object_name") == name
        ),
        None,
    )


def refuse_shape_changes(repository, catalogue, identities, directives) -> None:
    """Refuse, before any work, a declared kind or Table shape its kept data
    cannot have.

    ``identities`` are altered with their data kept, and their documents
    changed. Each is installed as a Table or Folder, so its document must
    still declare one. Only a Table has a shape. Its primary key, Not null
    list and identity column, recorded in ``_.TableDictionary``, must be
    unchanged, and a Table recorded as tracking changes must still declare
    it: its kept data holds ended rows, which an untracked load would compare
    with. A Table the catalogue holds no record of is not checked here.
    """

    from ..catalogue.claims import catalogue_columns
    from ..catalogue.projection import project_item_catalogue
    from ..catalogue.tables import TABLE_DICTIONARY

    refused = []
    for identity in sorted(identities, key=str):
        source = repository.source_documents.get(identity)
        if source is None or source.kind not in (TABLE, FOLDER):
            refused.append(
                f"  {identity}, {kept_by(repository, identity, directives)}: it is "
                "installed as a Table or Folder and now declared "
                + ("a pointer" if source is None else f"a {source.kind}")
            )
            continue
        if source.kind != TABLE:
            continue
        current = dictionary_row(catalogue, identity)
        desired = _row_of(
            project_item_catalogue(
                repository, item=identity.item, retained={identity}
            ).rows.get(TABLE_DICTIONARY.name, ()),
            *catalogue_columns(identity),
        )
        if current is None or desired is None:
            continue
        differences = [
            f"{described} {current.get(column) or 'none'} becomes "
            f"{desired.get(column) or 'none'}"
            for column, described in _DICTIONARY_SHAPE
            if (current.get(column) or None) != (desired.get(column) or None)
        ]
        if current.get(_TRACK_CHANGES) and not desired.get(_TRACK_CHANGES):
            differences.append(f"{TRACK_CHANGES} true becomes false, and {ENDED_ROWS}")
        if differences:
            refused.append(
                f"  {identity}, {kept_by(repository, identity, directives)}: "
                + "; ".join(differences)
            )
    if refused:
        lines = "\n".join(refused)
        raise BuildError(
            "These objects cannot keep their data, because the new document "
            "changes their kind or physical shape and their data would be kept "
            f"under a definition it does not match:\n{lines}\n{REMEDY}."
        )


def switched_on(repository, catalogue, identities) -> set:
    """Those of ``identities`` that start tracking changes with their data kept.

    A Table whose document declares ``Track changes: true`` and whose
    ``_.TableDictionary`` row does not record it. ``identities`` are altered
    with their data kept, and their documents changed.
    """

    found = set()
    for identity in identities:
        source = repository.source_documents.get(identity)
        if getattr(source, "kind", None) != TABLE or not source.document.tracked:
            continue
        if not (dictionary_row(catalogue, identity) or {}).get(_TRACK_CHANGES):
            found.add(identity)
    return found


def tracking_effects(repository, identities, *, target_by_item) -> tuple:
    """What a dry run says of each Table that starts tracking changes."""

    from ..dry_run import UPDATED
    from .effects import PlannedEffect

    effects = []
    for identity in sorted(identities, key=str):
        target = target_by_item[identity.item]
        document = repository.source_documents[identity].document
        effects.append(
            PlannedEffect(
                target.id,
                UPDATED,
                "table",
                identity.object_id.qualified,
                tracking_detail(document, warehouse=target.kind == "warehouse"),
            )
        )
    return tuple(effects)


def tracking_detail(document, *, warehouse: bool) -> str:
    """``starts tracking changes; content kept``, as a dry run says it.

    A Warehouse table's key constraint changes at its next load, and the text
    names the key it takes.
    """

    from .effects import CONTENT_KEPT

    keyed = (
        f", keyed by {', '.join(document.key_columns)} at its next load"
        if warehouse
        else ""
    )
    return f"starts tracking changes{keyed}; {CONTENT_KEPT}"


def verify_stage(repository, identities, *, item, target) -> PlannedStage | None:
    """The shape checks that run before anything else in the plan.

    One per Table among ``identities`` whose columns its document declares.
    Each provides :data:`VERIFIED` and ``PREPARED``. Every other root waits
    for both, so every other action in the plan, procedures and modules
    included, waits for every check and for decertification. A check that
    only compares needs nothing. One that reshapes a catalogue table
    (:func:`reshaped`) waits for every comparison.
    """

    def declared(identity) -> bool:
        source = repository.source_documents.get(identity)
        return (
            getattr(source, "kind", None) == TABLE
            and source.document.has_declared_schema
        )

    tables = sorted(
        (
            identity
            for identity in identities
            if identity.item == item and declared(identity)
        ),
        key=str,
    )
    if not tables:
        return None
    actions, payloads, provides, requires = [], {}, {}, {}
    for identity in tables:
        source = repository.source_documents[identity]
        slug = _slug(identity)
        reshape = target.kind == "warehouse" and reshaped(identity)
        if target.kind == "warehouse":
            content = warehouse_shape_check(source, reshape=reshape).encode("utf-8")
            executor, filename = "tsql", f"verify-{slug}.sql"
        else:
            ddl = source.create_ddl(destination=target.spark_target)
            instruction = json.loads(ddl.content)
            # Only what the author declared: a default-only upgrade leaves an
            # installed Table on its existing protocol.
            instruction["protocol_minima"] = {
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
        provides[action.id] = (
            (VERIFIED, PREPARED) if reshape else (VERIFIED, PREPARED, COMPARED)
        )
        requires[action.id] = (COMPARED,) if reshape else ()
    return PlannedStage(
        phase=BUILD,
        index=0,
        slug="verify-in-place",
        description="check that tables keeping their data keep their shape",
        payloads=payloads,
        batches=(
            BuildBatch(
                id=f"verify-{_slug(item)}", target_id=target.id, actions=tuple(actions)
            ),
        ),
        provides=provides,
        requires=requires,
    )


def reshaped(identity) -> bool:
    """Whether ``identity`` is a catalogue table a Build brings to its document.

    The tables only a Build writes hold rows projected from definitions, for
    every installation, so a newer Weaver's column is added by copying the
    table into its declared shape. ``_.Registry``, ``_.Installation`` and
    ``_.Mirror`` record what is installed, and a load or test writes the
    runtime tables while a Build runs; none of those is copied.
    """

    from ..catalogue.builtin import BUILTIN_ITEM
    from ..catalogue.tables import CATALOGUE_SCHEMA, DICTIONARY_TABLES

    return (
        identity.item == BUILTIN_ITEM
        and identity.object_id.schema == CATALOGUE_SCHEMA
        and identity.object_id.object in {table.name for table in DICTIONARY_TABLES}
    )


def replaced_by_upgrade(identity, catalogue) -> bool:
    """Whether ``upgrade-catalogue`` replaces this catalogue table itself.

    A legacy ``_.Installation`` is rebuilt with its identity columns by its
    own upgrade step, which waits for every check, so a check of the table
    would refuse the very shape that step upgrades.
    """

    from ..catalogue.builtin import BUILTIN_ITEM
    from ..catalogue.tables import CATALOGUE_SCHEMA, INSTALLATION

    return (
        catalogue.installation_upgrade is not None
        and identity.item == BUILTIN_ITEM
        and identity.object_id.schema == CATALOGUE_SCHEMA
        and identity.object_id.object == INSTALLATION.name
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


def warehouse_shape_check(source, *, reshape: bool = False) -> str:
    """A T-SQL script that fails when the document declares another shape.

    It creates the table the document declares in Weaver's ``_`` schema
    (:func:`scratch_table`), compares the two in ``sys.columns`` and drops it
    again. It reads no source: only the declared columns are compared.
    Clustering is not: the table's next load compares it.

    With ``reshape``, for a catalogue table (:func:`reshaped`), a difference
    is repaired instead: one transaction copies the columns both shapes hold
    into the declared table, swaps the names, drops the old table and adds the
    key constraint, so every installation's rows stay. A column the document
    no longer declares goes with the old table, and a renamed column is a new
    one, null until each item is next built. Each statement runs through
    ``sp_executesql``: ``catch`` does not see a statement of its own batch
    that fails to compile.
    """

    from ..declaration.tsql_ddl import _quote_multipart, declared_create_statement
    from ..etl import ETL_SCHEMA

    document = source.document
    scratch = scratch_table(document)
    quoted_scratch = _quote_multipart(scratch)
    quoted_target = _quote_multipart(document.qualified)
    create = declared_create_statement(document, quoted_scratch)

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

    if reshape:
        subject = literal(
            f"weaver: {document.qualified} shares no column with this Weaver "
            "version's document, so its rows cannot be kept: "
        )
        remedy = literal(f". {CATALOGUE_REMEDY}.")
    else:
        subject = literal(
            f"weaver: {document.qualified} cannot keep its data, because the "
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

{_reshape(document, quoted_scratch, quoted_target, literal) if reshape else ""}
drop table if exists {quoted_scratch};

if @weaver_shape_error is not null
begin
    declare @weaver_shape_message nvarchar(2048) = left(
        concat({subject}, @weaver_shape_error, {remedy}), 2048
    );
    throw {SHAPE_ERROR}, @weaver_shape_message, 1;
end;
"""


def _reshape(document, quoted_scratch, quoted_target, literal) -> str:
    """The copy and swap of :func:`warehouse_shape_check`, between its two drops.

    It clears ``@weaver_shape_error`` once the table has its declared shape,
    and leaves it for the refusal where the two shapes share no column, so
    no row could be kept.
    """

    from ..declaration.tsql_ddl import (
        _quote_part,
        _render_declared_pk,
        _split_identifier,
        _unquote_part,
    )

    schema, name = (
        _unquote_part(part) for part in _split_identifier(document.qualified)[-2:]
    )
    scratch = _unquote_part(_split_identifier(quoted_scratch)[-1])
    replaced = f"weaver_replaced_{scratch.removeprefix('weaver_shape_')}"
    quoted_replaced = f"{_quote_part(schema)}.{_quote_part(replaced)}"
    key = _render_declared_pk(document, quoted_target).strip()
    add_key = f"        exec sys.sp_executesql {literal(key)};\n" if key else ""
    return f"""
declare @weaver_shared nvarchar(max), @weaver_copy nvarchar(max);
select @weaver_shared = string_agg(
        convert(nvarchar(max), quotename(w.name)), N', '
    ) within group (order by w.column_id)
from sys.columns as w
join sys.columns as i
    on i.[object_id] = object_id({literal(quoted_target)}) and i.name = w.name
where w.[object_id] = object_id({literal(quoted_scratch)});

if @weaver_shape_error is not null and @weaver_shared is not null
begin
    set @weaver_copy = N'insert into ' + {literal(quoted_scratch)}
        + N' (' + @weaver_shared + N') select ' + @weaver_shared
        + N' from ' + {literal(quoted_target)} + N';';
    begin try
        begin transaction;
        exec sys.sp_executesql @weaver_copy;
        exec sp_rename {literal(quoted_target)}, {literal(replaced)};
        exec sp_rename {literal(quoted_scratch)}, {literal(name)};
        exec sys.sp_executesql {literal(f"drop table {quoted_replaced};")};
{add_key}        commit transaction;
        set @weaver_shape_error = null;
    end try
    begin catch
        if @@trancount > 0 rollback transaction;
        drop table if exists {quoted_scratch};
        throw;
    end catch;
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
    # Delta reports reader version 2 for a table-features protocol whose only
    # reader feature is column mapping, which it does once a statement such as
    # ALTER TABLE … CLUSTER BY adds a feature. That is the protocol a declared
    # reader version 3 asks for.
    features = int(detail.get("minWriterVersion") or 0) >= 7
    for key in ("minReaderVersion", "minWriterVersion"):
        asked = (declared or {}).get(key)
        have = detail.get(key)
        if asked is None or have is None or int(have) >= int(asked):
            continue
        if key == "minReaderVersion" and features and int(have) == 2:
            continue
        differences.append(f"Delta {key} is {have} and would be {asked}")
    return differences


def refuse_data_loss(
    selection, *, inventories, target_by_item, effects, changes
) -> None:
    """Fail, before any work, a plan that drops data the selection keeps.

    Each Table or Folder altered with its data kept
    (``selection.kept_data``) is checked against the plan's effects and the
    physical changes its actions declare; one dropped or removed is a defect
    in Weaver, never a plan to carry out.
    """

    from ..dry_run import DROPPED_DATA, PRUNED
    from .effects import DATA_LOST

    kept = {}
    for identity in selection.kept_data:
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
            "Weaver planned to drop the data of objects it keeps, by Prohibit "
            "rebuild or no_rebuild. This is a defect in Weaver; nothing was "
            "changed: " + ", ".join(sorted(map(str, lost)))
        )
