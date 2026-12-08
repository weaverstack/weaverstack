"""Plan removals from a bound target against an item's declared state.

Prune uses the inventory frozen during planning and only considers objects in
schemas and file areas managed by the bound item.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Iterable, Mapping

from ..catalogue.builtin import BUILTIN_ITEM
from ..catalogue.claims import stored_area
from ..catalogue.tables import (
    CATALOGUE_SCHEMA,
    STANDARD_SURFACE_TABLES,
    WAREHOUSE_SURFACE_TABLES,
    is_protected,
)
from ..declaration.metadata import FOLDER, TABLE, VIEW
from ..declaration.model import (
    FILE_SHAPE,
    MODEL_SHAPE,
    PROCEDURE_SHAPE,
    WeaverDocumentId,
    WeaverItemId,
    WeaverSchemaId,
)
from ..declaration.source import SourceDocument
from ..dry_run import PRUNED
from ..errors import BuildError
from ..etl import LOAD_ROOT, PROCEDURE_TYPE, item_runtime_artefacts
from ..fragments import standard_fragment
from ..store import Store, StoreNotFoundError
from ..targets import FILES_AREA, TABLES_AREA, ItemRef
from ..workspaces import CARRIER_AREA, CLI_AREA
from .changes import (
    FOLDER as FOLDER_KIND,
)
from .changes import (
    FOLDER_SCHEMA as FOLDER_SCHEMA_KIND,
)
from .changes import (
    SCHEMA as SCHEMA_KIND,
)
from .changes import (
    STORED_PROCEDURE as PROCEDURE_KIND,
)
from .changes import (
    TABLE as TABLE_KIND,
)
from .changes import (
    VIEW as VIEW_KIND,
)
from .changes import (
    TargetChange,
    removed,
)
from .dependencies import pruned_objects_key, runtime_removal_key
from .effects import (
    AREA_WITH_FOLDERS,
    AREA_WITH_SOME_SHORTCUTS,
    DATA_LOST,
    DEFINITION_ONLY,
    SCHEMA_WITH_SOME_SHORTCUTS,
    SCHEMA_WITH_TABLES,
    SCHEMA_WITH_VIEWS,
    SHORTCUT_ONLY,
    WITH_SHORTCUTS,
    PlannedEffect,
    leftover_of,
)
from .models import (
    PRUNE_FOLDER,
    PRUNE_PROCEDURE,
    PRUNE_SCHEMA,
    PRUNE_TABLE,
    PRUNE_VIEW,
    BuildBatch,
    InstallAction,
)
from .payloads import sha256_hex
from .sql_templates import render_sql_statement, tsql_ident
from .stages import PRUNE, PlannedStage
from .targets import WAREHOUSE_TARGET, BoundTarget

#: Weaver-owned Files areas that are not item Folder objects.
_RESERVED_FILES_AREAS = frozenset({CLI_AREA, CARRIER_AREA})

#: Delta schemas Weaver does not manage.
_RESERVED_SCHEMAS = frozenset({"dbo", CATALOGUE_SCHEMA})

#: Weaver's fixed Warehouse entry points, such as ``_.Load``. Every Warehouse
#: item declares them, and prune never removes them.
_FIXED_PROCEDURES = frozenset(
    path.removeprefix("programmables/").removesuffix(".sql").casefold()
    for path in standard_fragment("Warehouse")
    if path.startswith("programmables/")
)

#: Warehouse schemas that belong to the engine rather than to any item.
_RESERVED_SQL_SCHEMAS = frozenset(
    {"dbo", "guest", "information_schema", "sys", "queryinsights", "_rsc"}
)


#: Catalogue tables an item presents under ``_``, which Weaver maintains
#: itself. A Warehouse presents every one a Lakehouse does.
_RUNTIME_REFERENCES = frozenset(
    f"{CATALOGUE_SCHEMA}.{table.name}".casefold() for table in WAREHOUSE_SURFACE_TABLES
)


def _pruned(
    effects: list | None,
    target,
    kind: str,
    name: str,
    detail: str | None,
    owners: frozenset[str] = frozenset(),
) -> None:
    """Record what prune removes, unless it is Weaver's own machinery.

    Weaver's ``_`` schema, its runtime Files tree and the runtime tables an item
    presents are rebuilt by Weaver and mean nothing to a person. Anything else
    under ``_``, such as a procedure written by hand, is listed. ``owners`` are
    the managed objects of this kind, beside which a load leaves its rejects and
    staging.
    """

    if effects is None:
        return
    folded = name.casefold()
    machinery = (
        folded == CATALOGUE_SCHEMA
        or (kind == "folder" and folded.startswith(f"{CATALOGUE_SCHEMA}."))
        or (kind in ("table", "view") and folded in _RUNTIME_REFERENCES)
    )
    if not machinery:
        if detail == DATA_LOST and kind in ("table", "folder"):
            detail = leftover_of(name, owners) or detail
        effects.append(PlannedEffect(target.id, PRUNED, kind, name, detail))


def _lost_unless(qualified: str, shortcuts: Iterable[str]) -> str:
    """Removing a shortcut loses no data: its source keeps it."""

    return SHORTCUT_ONLY if _holds(shortcuts, qualified) else DATA_LOST


@dataclass(frozen=True)
class _Managed:
    """The keep-set the build diffs the target against, folded for comparison."""

    schemas: frozenset[str]
    folder_schemas: frozenset[str]
    folders: frozenset[str]
    tables: frozenset[str]
    views: frozenset[str]
    #: Document object names, independent of declared kind. Prune spares kind
    #: changes for managed drop; shortcut destinations stay out of this set.
    declared_objects: frozenset[str]
    #: Procedures the repository declares or a Registry row claims. A claimed
    #: procedure the repository dropped is removed through its claim.
    procedures: frozenset[str] = frozenset()


@dataclass(frozen=True)
class TargetInventory:
    """Transport-neutral physical state prepared before bundle generation.

    Load files and procedures are included because reconciliation treats an
    absent object as stale.
    """

    target_id: str
    kind: str
    target_name: str
    schemas: tuple[str, ...] = ()
    folder_schemas: tuple[str, ...] = ()
    folders: tuple[str, ...] = ()
    tables: tuple[str, ...] = ()
    views: tuple[str, ...] = ()
    #: Deployed load files, as ``<path beneath Files>/<filename>``.
    files: tuple[str, ...] = ()
    #: Generated load procedures, as ``<schema>.<name>``.
    procedures: tuple[str, ...] = ()
    #: Which of the catalogue's runtime tables this target already presents, by
    #: table name. Its own field because ``_`` is Weaver's rather than the item's,
    #: and so is outside the schemas the rest of this inventory reports.
    runtime_references: tuple[str, ...] = ()
    #: Which of ``tables`` and ``folders`` are OneLake shortcuts. Removing one
    #: removes only the shortcut; its source keeps the data.
    shortcut_tables: tuple[str, ...] = ()
    shortcut_folders: tuple[str, ...] = ()
    workspace_id: str | None = None
    item_id: str | None = None
    workspace_name: str | None = None

    def to_mapping(self) -> dict[str, object]:
        return {
            "format_version": 1,
            "target_id": self.target_id,
            "kind": self.kind,
            "target_name": self.target_name,
            "schemas": list(self.schemas),
            "folder_schemas": list(self.folder_schemas),
            "folders": list(self.folders),
            "tables": list(self.tables),
            "views": list(self.views),
            "files": list(self.files),
            "procedures": list(self.procedures),
            "runtime_references": list(self.runtime_references),
            "shortcut_tables": list(self.shortcut_tables),
            "shortcut_folders": list(self.shortcut_folders),
            "workspace_id": self.workspace_id,
            "workspace_name": self.workspace_name,
            "item_id": self.item_id,
        }

    @classmethod
    def from_mapping(cls, mapping) -> "TargetInventory":
        version = mapping.get("format_version")
        if version != 1:
            raise BuildError(
                f"unsupported target inventory format_version {version!r}; expected 1"
            )
        return cls(
            target_id=mapping["target_id"],
            kind=mapping["kind"],
            target_name=mapping["target_name"],
            schemas=tuple(mapping.get("schemas", ())),
            folder_schemas=tuple(mapping.get("folder_schemas", ())),
            folders=tuple(mapping.get("folders", ())),
            tables=tuple(mapping.get("tables", ())),
            views=tuple(mapping.get("views", ())),
            files=tuple(mapping.get("files", ())),
            procedures=tuple(mapping.get("procedures", ())),
            runtime_references=tuple(mapping.get("runtime_references", ())),
            shortcut_tables=tuple(mapping.get("shortcut_tables", ())),
            shortcut_folders=tuple(mapping.get("shortcut_folders", ())),
            workspace_id=mapping.get("workspace_id"),
            workspace_name=mapping.get("workspace_name"),
            item_id=mapping.get("item_id"),
        )

    def update_using(self, plan) -> "TargetInventory":
        """Return the inventory predicted by this plan's declared target changes.

        The prediction reads the summary directly and does not model executor
        behaviour from actions. Action ids hold the summary and actions to a bijection.
        """

        from .changes import TargetChange, apply_to

        changes = (plan.build_envelope or {}).get("target_changes", {})
        return apply_to(
            self,
            tuple(
                TargetChange.from_mapping(c) for c in changes.get(self.target_id, ())
            ),
        )

    def has_object(self, schema: str, name: str, object_type: str) -> bool:
        """Return whether the matching inventory collection holds this object.

        Catalogue area prefixes are removed because Fabric inventories report
        Lakehouse schemas without them. Unknown object types are rejected rather
        than treated as absent.
        """

        if object_type == "semantic_model":
            return self.kind == "semanticmodel"
        if object_type == "report":
            return self.kind == "report"
        _area, schema = stored_area(schema)
        if object_type == "file":
            # A file schema is its path beneath Files.
            return _holds(self.files, f"{schema}/{name}")
        if object_type == "stored_procedure":
            return _holds(self.procedures, f"{schema}.{name}")
        if object_type == "folder":
            return _holds(self.folders, f"{schema}.{name}")
        if object_type == "schema":
            return schema.casefold() == name.casefold() and _holds(self.schemas, schema)
        if (
            schema.casefold() == CATALOGUE_SCHEMA.casefold()
            and object_type == ("view" if self.kind == WAREHOUSE_TARGET else "table")
            and _holds(self.runtime_references, name)
        ):
            return True
        if object_type == "table":
            return _holds(self.tables, f"{schema}.{name}")
        if object_type == "view":
            return _holds(self.views, f"{schema}.{name}")
        raise BuildError(f"target inventory cannot inspect object type {object_type!r}")

    def physical_type(self, identity: WeaverDocumentId | WeaverSchemaId) -> str | None:
        """Return the physical kind installed under a repository identity.

        Inventory, not Registry, determines destructive action. Relations may be
        tables or views; shaped identities name one physical collection.
        """

        if isinstance(identity, WeaverSchemaId):
            return "schema" if _holds(self.schemas, identity.schema) else None

        schema = identity.object_id.schema
        name = identity.object_id.object
        if identity.shape == MODEL_SHAPE:
            return "semantic_model" if self.kind == "semanticmodel" else None
        if (
            identity.item.item_type == "Report"
            and identity == WeaverDocumentId.report_root(identity.item)
        ):
            return "report" if self.kind == "report" else None
        if identity.shape == FILE_SHAPE:
            return "file" if self.has_object(schema, name, "file") else None
        if identity.shape == PROCEDURE_SHAPE:
            return (
                "stored_procedure"
                if self.has_object(schema, name, "stored_procedure")
                else None
            )
        if identity.is_files:
            return "folder" if self.has_object(schema, name, "folder") else None
        held = tuple(
            object_type
            for object_type in ("table", "view")
            if self.has_object(schema, name, object_type)
        )
        if len(held) > 1:
            raise BuildError(
                f"target inventory reports {identity} as both a table and a view"
            )
        return held[0] if held else None


def _holds(values: Iterable[str], qualified: str) -> bool:
    return qualified.casefold() in {value.casefold() for value in values}


def _within(schema: str, names: Iterable[str]) -> list[str]:
    """The ``schema.name`` objects among ``names`` that are in ``schema``."""

    return [
        name for name in names if name.split(".", 1)[0].casefold() == schema.casefold()
    ]


def read_lakehouse_inventory(
    target: BoundTarget,
    *,
    resolver,
    store: Store,
    catalogue=None,
    known_views=None,
) -> TargetInventory:
    """Read every Weaver-manageable object in one Lakehouse.

    Storage answers everything but the views, which exist only in the
    catalogue, so ``catalogue`` is optional and its absence means the views cannot
    be listed rather than that there are none. ``known_views`` names the
    ``schema.name`` views Weaver recorded installing here.
    """

    lakehouse = ItemRef(target.name)
    tables_root = resolver.tables_root(lakehouse)
    files_root = resolver.files_root(lakehouse)
    enumerate_shortcuts = getattr(resolver, "onelake_shortcuts", None)
    shortcuts = tuple(enumerate_shortcuts(lakehouse)) if enumerate_shortcuts else ()
    # OneLake exposes a schema shortcut's source objects beneath the local root.
    # Exclude them: they are inside the shortcut, and deleting one there deletes
    # it in the producer.
    shortcut_schemas = {
        shortcut.name.casefold()
        for shortcut in shortcuts
        if shortcut.path.strip("/").casefold() == TABLES_AREA.casefold()
    }
    control_item = target.logical_item_name == "_weaver"
    reserved_schemas = set(_RESERVED_SCHEMAS)
    if control_item:
        reserved_schemas.discard(CATALOGUE_SCHEMA)
    table_schema_entries = tuple(
        entry
        for entry in _child_dirs(store, tables_root)
        if (
            entry.name.casefold() == CATALOGUE_SCHEMA.casefold()
            if control_item
            else entry.name.casefold() not in reserved_schemas
        )
    )
    schemas = tuple(entry.name for entry in table_schema_entries)
    listed_schemas = {entry.name.casefold() for entry in table_schema_entries}
    if (
        control_item
        and catalogue is not None
        and catalogue.schema_exists(CATALOGUE_SCHEMA)
        and CATALOGUE_SCHEMA.casefold() not in {schema.casefold() for schema in schemas}
    ):
        # An empty catalogue schema has no Tables/_ directory. Only the control
        # item may recover that schema from catalogue state.
        schemas += (CATALOGUE_SCHEMA,)
    tables = tuple(
        f"{schema}.{entry.name}"
        for schema in schemas
        if schema.casefold() not in shortcut_schemas
        for entry in _child_dirs(
            store,
            tables_root / schema,
            known_directory=schema.casefold() in listed_schemas,
        )
    )
    # The control item's Files area also holds working directories that are not
    # Folder objects. Inventory only its declared ``_`` area.
    folder_schema_entries = tuple(
        entry
        for entry in _child_dirs(store, files_root)
        if (
            entry.name.casefold() == CATALOGUE_SCHEMA.casefold()
            if control_item
            else entry.name not in _RESERVED_FILES_AREAS
        )
    )
    folders = tuple(
        f"{entry.name}.{child.name}"
        for entry in folder_schema_entries
        for child in _child_dirs(store, entry.location, known_directory=True)
    )
    views: tuple[str, ...] = ()
    if catalogue is not None:
        views, unstored = _catalogue_relations(
            catalogue,
            schemas=[s for s in schemas if s.casefold() not in shortcut_schemas],
            named={table.casefold() for table in tables}
            | {
                f"{shortcut.path.split('/', 1)[1]}.{shortcut.name}".casefold()
                for shortcut in shortcuts
                if shortcut.path.strip("/")
                .casefold()
                .startswith(TABLES_AREA.casefold() + "/")
            },
            known_views={name.casefold() for name in known_views or ()},
        )
        tables += unstored
    # Runtime references are shortcuts under Tables/_, whether or not Spark has
    # registered them as tables. The ordinary schema inventory excludes ``_``.
    references = tuple(
        table.name
        for table in STANDARD_SURFACE_TABLES
        if store.exists(tables_root / CATALOGUE_SCHEMA / table.name)
    )
    files = () if control_item else _load_files(store, files_root)
    return TargetInventory(
        target_id=target.id,
        kind=target.kind,
        target_name=target.name,
        schemas=tuple(sorted(schemas, key=str.casefold)),
        folder_schemas=tuple(
            sorted((entry.name for entry in folder_schema_entries), key=str.casefold)
        ),
        folders=tuple(sorted(folders, key=str.casefold)),
        tables=tuple(sorted(tables, key=str.casefold)),
        views=tuple(sorted(views, key=str.casefold)),
        files=files,
        runtime_references=references,
        shortcut_tables=_shortcuts_in(shortcuts, TABLES_AREA, tables),
        shortcut_folders=_shortcuts_in(shortcuts, FILES_AREA, folders),
    )


def _shortcuts_in(shortcuts, area: str, names) -> tuple[str, ...]:
    """Return the ``schema.name`` objects among ``names`` that are shortcuts in ``area``."""

    paths = {
        f"{shortcut.path.strip('/').split('/', 1)[1]}.{shortcut.name}".casefold()
        for shortcut in shortcuts
        if shortcut.path.strip("/").casefold().startswith(area.casefold() + "/")
    }
    return tuple(
        sorted((name for name in names if name.casefold() in paths), key=str.casefold)
    )


def _load_files(store: Store, files_root) -> tuple[str, ...]:
    """Return deployed load files as paths beneath ``Files``.

    Only the runtime tree contains individually claimed files. Other Files
    content may be data inside a Folder object.
    """

    root = files_root / LOAD_ROOT.split("/")[0]
    if not store.exists(root) or not store.is_directory(root):
        return ()
    prefix = files_root.value.rstrip("/") + "/"
    return tuple(
        sorted(
            (
                entry.location.value[len(prefix) :]
                for entry in store.list(root, recursive=True)
                if not entry.is_directory
            ),
            key=str.casefold,
        )
    )


def _catalogue_relations(catalogue, *, schemas, named, known_views):
    """Split the relations storage does not name into views and unstored tables.

    Views exist only in the Spark catalogue, and one relation listing names
    them with every table. A relation Weaver recorded as a view is one; any
    other is resolved by name, and a registered table whose storage is missing
    is a table, so prune drops it as one.
    """

    views, unstored = [], []
    for schema in schemas:
        unresolved = []
        for relation in catalogue.relations(schema):
            qualified = f"{schema}.{relation}"
            if qualified.casefold() in named:
                continue
            if qualified.casefold() in known_views:
                views.append(qualified)
            else:
                unresolved.append(relation)
        if unresolved:
            resolved = {
                name.casefold() for name in catalogue.views_among(schema, unresolved)
            }
            for relation in unresolved:
                kind = views if relation.casefold() in resolved else unstored
                kind.append(f"{schema}.{relation}")
    return tuple(views), tuple(unstored)


def read_warehouse_inventory(target: BoundTarget, *, sql) -> TargetInventory:
    """Read every Weaver-manageable schema, table, view and procedure.

    The built-in item exposes only ``_`` so prune cannot remove user schemas from
    a Warehouse that also hosts the catalogue.
    """

    catalogue_item = target.logical_item_name == "_weaver"

    def managed(schema: str) -> bool:
        if catalogue_item:
            return schema.casefold() == CATALOGUE_SCHEMA.casefold()
        return schema.casefold() not in _RESERVED_SQL_SCHEMAS

    rows = sql.query(
        """
        select schema_name(objects.schema_id) as schema_name,
               objects.name as object_name,
               objects.type as object_type
        from sys.objects as objects
        where objects.is_ms_shipped = 0
          and objects.type in (N'U', N'V', N'P')
        order by schema_name(objects.schema_id), objects.name
        """
    )
    objects = [
        (
            str(row["schema_name"]),
            str(row["object_name"]),
            str(row["object_type"]).strip(),
        )
        for row in rows
        if managed(str(row["schema_name"]))
    ]
    schema_rows = sql.query(
        """
        select schemas.name as name
        from sys.schemas as schemas
        left join sys.database_principals as owners
          on owners.principal_id = schemas.principal_id
        where owners.is_fixed_role is null or owners.is_fixed_role = 0
        """
    )
    schemas = tuple(
        sorted(
            {str(row["name"]) for row in schema_rows if managed(str(row["name"]))},
            key=str.casefold,
        )
    )
    return TargetInventory(
        target_id=target.id,
        kind=target.kind,
        target_name=target.name,
        schemas=schemas,
        tables=tuple(
            sorted(
                (f"{schema}.{name}" for schema, name, kind in objects if kind == "U"),
                key=str.casefold,
            )
        ),
        views=tuple(
            sorted(
                (f"{schema}.{name}" for schema, name, kind in objects if kind == "V"),
                key=str.casefold,
            )
        ),
        procedures=tuple(
            sorted(
                (f"{schema}.{name}" for schema, name, kind in objects if kind == "P"),
                key=str.casefold,
            )
        ),
    )


def render_warehouse_inventory_prune(
    target: BoundTarget,
    inventory: TargetInventory,
    managed: _Managed,
    payloads: dict[str, bytes],
    *,
    effects: list | None = None,
) -> tuple[tuple[InstallAction, ...], tuple[TargetChange, ...]]:
    """Prune what the Warehouse holds outside ``managed``.

    ``effects`` receives what a person reads about each removal.
    """

    actions: list[InstallAction] = []
    changes: list[TargetChange] = []

    # A name is spared when the keep-set needs it as this kind, and also when a
    # document declares it as the other one. See :class:`_Managed`.
    def spared(qualified: str, same_kind) -> bool:
        folded = qualified.casefold()
        return folded in same_kind or folded in managed.declared_objects

    def protected(qualified: str) -> bool:
        """Return whether this is a catalogue table, which prune never removes.

        A same-named view is a local reference with the ordinary keep-set
        lifecycle. The built-in item declares every catalogue table.
        """

        schema, _, name = qualified.partition(".")
        return is_protected(schema, name)

    for qualified in inventory.views:
        if not spared(qualified, managed.views):
            schema, name = qualified.split(".", 1)
            actions.append(
                _drop_action(
                    target,
                    PRUNE_VIEW,
                    "view",
                    qualified,
                    render_sql_statement(
                        "tsql",
                        "drop_view_if_exists",
                        relation=f"{tsql_ident(schema)}.{tsql_ident(name)}",
                    ),
                    payloads,
                    executor="tsql",
                    extension=".sql",
                )
            )
            changes.append(removed(VIEW_KIND, qualified, actions[-1].id))
            _pruned(effects, target, "view", qualified, DEFINITION_ONLY)
    for qualified in inventory.tables:
        if not spared(qualified, managed.tables) and not protected(qualified):
            schema, name = qualified.split(".", 1)
            actions.append(
                _drop_action(
                    target,
                    PRUNE_TABLE,
                    "table",
                    qualified,
                    render_sql_statement(
                        "tsql",
                        "drop_table_if_exists",
                        relation=f"{tsql_ident(schema)}.{tsql_ident(name)}",
                    ),
                    payloads,
                    executor="tsql",
                    extension=".sql",
                )
            )
            changes.append(removed(TABLE_KIND, qualified, actions[-1].id))
            _pruned(effects, target, "table", qualified, DATA_LOST, managed.tables)
    for qualified in inventory.procedures:
        folded = qualified.casefold()
        if folded not in managed.procedures and folded not in _FIXED_PROCEDURES:
            schema, name = qualified.split(".", 1)
            actions.append(
                _drop_action(
                    target,
                    PRUNE_PROCEDURE,
                    "procedure",
                    _procedure_slug(qualified),
                    render_sql_statement(
                        "tsql",
                        "drop_procedure",
                        procedure=f"{tsql_ident(schema)}.{tsql_ident(name)}",
                    ),
                    payloads,
                    executor="tsql",
                    extension=".sql",
                )
            )
            changes.append(removed(PROCEDURE_KIND, qualified, actions[-1].id))
            _pruned(effects, target, "stored_procedure", qualified, DEFINITION_ONLY)
    for schema in inventory.schemas:
        if schema.casefold() not in managed.schemas:
            actions.append(
                _drop_action(
                    target,
                    PRUNE_SCHEMA,
                    "schema",
                    schema,
                    render_sql_statement(
                        "tsql", "drop_schema", schema=tsql_ident(schema)
                    ),
                    payloads,
                    executor="tsql",
                    extension=".sql",
                )
            )
            changes.append(removed(SCHEMA_KIND, schema, actions[-1].id))
            # A Warehouse drops only an empty schema; prune empties it first.
            _pruned(effects, target, "schema", schema, DEFINITION_ONLY)
    return tuple(actions), tuple(changes)


def render_lakehouse_inventory_prune(
    target: BoundTarget,
    inventory: TargetInventory,
    managed: _Managed,
    payloads: dict[str, bytes],
    *,
    effects: list | None = None,
) -> tuple[tuple[InstallAction, ...], tuple[TargetChange, ...]]:
    """Prune what the Lakehouse holds outside ``managed``.

    A schema nothing declares is dropped with ``CASCADE``, taking its tables
    and views with it, so ``effects`` lists each of them as well as the schema.
    A Files schema nothing declares is one recursive delete. Neither reaches
    through a shortcut: a table or Folder that is one goes as a shortcut, and
    its source keeps the data.
    """

    actions: list[InstallAction] = []
    changes: list[TargetChange] = []

    def spared(qualified: str, same_kind) -> bool:
        folded = qualified.casefold()
        return folded in same_kind or folded in managed.declared_objects

    def protected(qualified: str) -> bool:
        schema, _, name = qualified.partition(".")
        return is_protected(schema, name)

    orphan_schemas = {
        schema.casefold()
        for schema in inventory.schemas
        if schema.casefold() not in managed.schemas
    }
    for qualified in inventory.views:
        schema, name = qualified.split(".", 1)
        if schema.casefold() not in orphan_schemas and not spared(
            qualified, managed.views
        ):
            actions.append(
                _drop_action(
                    target,
                    PRUNE_VIEW,
                    "view",
                    qualified,
                    render_sql_statement(
                        "spark_sql",
                        "drop_view_if_exists",
                        relation=target.spark_target.qualify(schema, name),
                    ),
                    payloads,
                )
            )
            changes.append(removed(VIEW_KIND, qualified, actions[-1].id))
            _pruned(effects, target, "view", qualified, DEFINITION_ONLY)
    for qualified in inventory.tables:
        schema, name = qualified.split(".", 1)
        if (
            schema.casefold() not in orphan_schemas
            and not spared(qualified, managed.tables)
            and not protected(qualified)
        ):
            actions.append(
                _drop_action(
                    target,
                    PRUNE_TABLE,
                    "table",
                    qualified,
                    render_sql_statement(
                        "spark_sql",
                        "drop_table_if_exists",
                        relation=target.spark_target.qualify(schema, name),
                    ),
                    payloads,
                )
            )
            changes.append(removed(TABLE_KIND, qualified, actions[-1].id))
            _pruned(
                effects,
                target,
                "table",
                qualified,
                _lost_unless(qualified, inventory.shortcut_tables),
                managed.tables,
            )
    for schema in inventory.folder_schemas:
        if schema.casefold() not in managed.folder_schemas:
            actions.append(_prune_folder_action(target, f"folder:{schema}"))
            changes.append(removed(FOLDER_SCHEMA_KIND, schema, actions[-1].id))
            # Removing the directory removes a shortcut in it, not its source.
            inside = _within(schema, inventory.folders)
            pointers = [n for n in inside if _holds(inventory.shortcut_folders, n)]
            if not pointers:
                detail = AREA_WITH_FOLDERS
            elif len(pointers) == len(inside):
                detail = WITH_SHORTCUTS
            else:
                detail = AREA_WITH_SOME_SHORTCUTS
                for name in inside:
                    _pruned(
                        effects,
                        target,
                        "folder",
                        name,
                        _lost_unless(name, inventory.shortcut_folders),
                    )
            _pruned(effects, target, "folder_schema", schema, detail)
    for qualified in inventory.folders:
        schema, _name = qualified.split(".", 1)
        if (
            schema.casefold() in managed.folder_schemas
            and qualified.casefold() not in managed.folders
        ):
            actions.append(_prune_folder_action(target, f"folder:{qualified}"))
            changes.append(removed(FOLDER_KIND, qualified, actions[-1].id))
            _pruned(
                effects,
                target,
                "folder",
                qualified,
                _lost_unless(qualified, inventory.shortcut_folders),
                managed.folders,
            )
    for schema in inventory.schemas:
        if schema.casefold() in orphan_schemas:
            actions.append(
                _drop_action(
                    target,
                    PRUNE_SCHEMA,
                    "schema",
                    schema,
                    render_sql_statement(
                        "spark_sql",
                        "drop_schema",
                        schema=target.spark_target.qualified_schema(schema),
                    ),
                    payloads,
                )
            )
            changes.append(removed(SCHEMA_KIND, schema, actions[-1].id))
            # ``DROP SCHEMA ... CASCADE`` takes what the schema holds, and a
            # table shortcut in it goes as a shortcut: its source keeps the data.
            tables = _within(schema, inventory.tables)
            views = _within(schema, inventory.views)
            pointers = [n for n in tables if _holds(inventory.shortcut_tables, n)]
            for name in tables:
                _pruned(
                    effects,
                    target,
                    "table",
                    name,
                    _lost_unless(name, inventory.shortcut_tables),
                )
            for name in views:
                _pruned(effects, target, "view", name, DEFINITION_ONLY)
            if pointers and len(pointers) == len(tables):
                detail = WITH_SHORTCUTS
            elif pointers:
                detail = SCHEMA_WITH_SOME_SHORTCUTS
            elif tables:
                detail = SCHEMA_WITH_TABLES
            elif views:
                detail = SCHEMA_WITH_VIEWS
            else:
                detail = DEFINITION_ONLY
            _pruned(effects, target, "schema", schema, detail)
    return tuple(actions), tuple(changes)


def managed_lakehouse_sets(
    documents: Mapping[str, SourceDocument],
    *,
    shortcut_destinations: Iterable[WeaverDocumentId] = (),
    load_identities: Iterable[WeaverDocumentId] = (),
    claimed_procedures: Iterable[str] = (),
) -> _Managed:
    tables = {d.qualified for d in documents.values() if d.kind == TABLE}
    views = {d.qualified for d in documents.values() if d.kind == VIEW}
    folders = {d.qualified for d in documents.values() if d.kind == FOLDER}
    declared_objects = tables | views
    shortcut_schemas = set()
    for destination in shortcut_destinations:
        identity = getattr(destination, "object_id", None)
        if identity is None:
            shortcut_schemas.add(destination.schema.lower())
        elif destination.is_files:
            folders.add(identity.qualified)
        else:
            tables.add(identity.qualified)
    return _finalise_managed_sets(
        tables=tables,
        views=views,
        folders=folders,
        declared_objects=declared_objects,
        shortcut_schemas=shortcut_schemas,
        load_identities=load_identities,
        claimed_procedures=claimed_procedures,
    )


def managed_warehouse_sets(
    documents: Mapping[str, SourceDocument],
    *,
    shortcut_destinations: Iterable[WeaverDocumentId] = (),
    load_identities: Iterable[WeaverDocumentId] = (),
    claimed_procedures: Iterable[str] = (),
) -> _Managed:
    tables = {d.qualified for d in documents.values() if d.kind == TABLE}
    views = {d.qualified for d in documents.values() if d.kind == VIEW}
    declared_objects = tables | views
    shortcut_schemas = set()
    for destination in shortcut_destinations:
        identity = getattr(destination, "object_id", None)
        if identity is None:
            shortcut_schemas.add(destination.schema.lower())
        else:
            views.add(identity.qualified)
    return _finalise_managed_sets(
        tables=tables,
        views=views,
        folders=set(),
        declared_objects=declared_objects,
        shortcut_schemas=shortcut_schemas,
        load_identities=load_identities,
        claimed_procedures=claimed_procedures,
    )


def _finalise_managed_sets(
    *,
    tables,
    views,
    folders,
    declared_objects,
    shortcut_schemas,
    load_identities,
    claimed_procedures=(),
) -> _Managed:
    """Fold names for comparison and include schemas implied by load procedures.

    Deriving ``_`` from procedure artefacts keeps it only while a Warehouse has
    generated load procedures. The Lakehouse runtime tree is a declared folder.
    """

    load_identities = tuple(load_identities)
    schemas = {name.split(".", 1)[0].lower() for name in tables | views}
    schemas.update(shortcut_schemas)
    schemas.update(
        identity.object_id.schema.lower()
        for identity in load_identities
        if identity.shape == PROCEDURE_SHAPE
    )
    procedures = {
        identity.object_id.qualified.casefold()
        for identity in load_identities
        if identity.shape == PROCEDURE_SHAPE
    }
    procedures.update(name.casefold() for name in claimed_procedures)
    return _Managed(
        schemas=frozenset(schemas),
        folder_schemas=frozenset(name.split(".", 1)[0].lower() for name in folders),
        folders=frozenset(name.lower() for name in folders),
        tables=frozenset(name.lower() for name in tables),
        views=frozenset(name.lower() for name in views),
        declared_objects=frozenset(name.lower() for name in declared_objects),
        procedures=frozenset(procedures),
    )


def lakehouse_prune_stage(
    repository,
    selected_ids,
    *,
    item: WeaverItemId,
    target,
    inventory,
    registered: Mapping | None = None,
) -> PlannedStage | None:
    return _item_prune_stage(
        repository,
        selected_ids,
        item=item,
        target=target,
        inventory=inventory,
        registered=registered,
        managed_builder=managed_lakehouse_sets,
        renderer=render_lakehouse_inventory_prune,
    )


def warehouse_prune_stage(
    repository,
    selected_ids,
    *,
    item: WeaverItemId,
    target,
    inventory,
    registered: Mapping | None = None,
) -> PlannedStage | None:
    return _item_prune_stage(
        repository,
        selected_ids,
        item=item,
        target=target,
        inventory=inventory,
        registered=registered,
        managed_builder=managed_warehouse_sets,
        renderer=render_warehouse_inventory_prune,
    )


def _item_prune_stage(
    repository,
    selected_ids,
    *,
    item,
    target,
    inventory,
    managed_builder,
    renderer,
    registered: Mapping | None = None,
) -> PlannedStage | None:
    if item == BUILTIN_ITEM:
        # The catalogue item declares no procedures, and its Warehouse may also
        # host an item whose procedures share ``_``.
        inventory = replace(inventory, procedures=())
    documents = {
        str(identity): repository.source_documents[identity]
        for identity in selected_ids
        if identity.item == item
    }
    managed = managed_builder(
        documents,
        shortcut_destinations={
            declaration.destination
            for declaration in repository.shortcuts
            if declaration.destination.item == item
        }
        | {
            reference.destination
            for reference in repository.logical_shortcuts
            if reference.destination.item == item
        },
        load_identities=[
            artefact.identity
            for artefact in item_runtime_artefacts(repository, item=item)
        ],
        claimed_procedures=[
            identity.object_id.qualified
            for identity, document in (registered or {}).items()
            if identity.item == item and document.object_type == PROCEDURE_TYPE
        ],
    )
    payloads: dict[str, bytes] = {}
    effects: list[PlannedEffect] = []
    actions, changes = renderer(target, inventory, managed, payloads, effects=effects)
    if not actions:
        return None

    item_slug = _slug(item)
    prefixed = tuple(_prefixed(action, item_slug) for action in actions)
    # A schema drop needs its remaining objects gone; other prunes are
    # independent. Runtime installs follow every prune on the target, because a
    # prune of an unmanaged file can remove the folder an install writes into.
    objects = pruned_objects_key(target.id)
    return PlannedStage(
        phase=PRUNE,
        slug="item-prune",
        description="prune unmanaged objects by logical item",
        payloads={f"{item_slug}-{name}": data for name, data in payloads.items()},
        changes={
            target.id: tuple(
                replace(change, action_id=f"{item_slug}-{change.action_id}")
                for change in changes
            )
        },
        batches=(
            BuildBatch(
                id=f"item-prune-{item_slug}",
                target_id=target.id,
                actions=prefixed,
            ),
        ),
        provides={
            action.id: (objects,) for action in prefixed if action.kind != PRUNE_SCHEMA
        },
        # A Warehouse refuses to drop a schema that still holds a procedure,
        # including a runtime one this build removes.
        requires={
            action.id: (objects, runtime_removal_key(target.id))
            for action in prefixed
            if action.kind == PRUNE_SCHEMA
        },
        effects=tuple(effects),
    )


def _slug(value) -> str:
    return str(value).replace("/", "--").replace(" ", "-").replace(":", "-")


_UNSAFE_SLUG = re.compile(r"[^A-Za-z0-9_-]+")


def _procedure_slug(qualified: str) -> str:
    """A file-safe action and payload name for a hand-written procedure.

    Its name may hold any character a Warehouse accepts, so two names can
    reduce to one readable slug; the hash of the exact name keeps them apart.
    """

    readable = _UNSAFE_SLUG.sub("-", qualified).strip("-") or "procedure"
    return f"{readable}-{sha256_hex(qualified.encode('utf-8'))[:8]}"


def _prefixed(action: InstallAction, item_slug: str) -> InstallAction:
    return replace(
        action,
        id=f"{item_slug}-{action.id}",
        payload=None if action.payload is None else f"{item_slug}-{action.payload}",
    )


def _drop_action(
    target,
    kind,
    slug,
    name,
    statement,
    payloads,
    *,
    executor: str = "spark_sql",
    extension: str = ".spark.sql",
) -> InstallAction:
    content = statement.encode("utf-8")
    filename = f"{slug}-{name}{extension}"
    payloads[filename] = content
    return InstallAction(
        id=f"prune-{slug}-{name}",
        kind=kind,
        resource_node_id=None,
        executor=executor,
        payload=filename,
        payload_sha256=sha256_hex(content),
    )


def _prune_folder_action(target, resource: str) -> InstallAction:
    return InstallAction(
        id=f"prune-{resource}",
        kind=PRUNE_FOLDER,
        resource_node_id=resource,
        executor="folder",
        payload=None,
        payload_sha256=None,
    )


def _child_dirs(store: Store, root, *, known_directory: bool = False) -> list:
    if not known_directory and (not store.exists(root) or not store.is_directory(root)):
        return []
    try:
        entries = store.list(root)
    except StoreNotFoundError:
        if known_directory:
            return []
        raise
    return sorted(
        (entry for entry in entries if entry.is_directory), key=lambda e: e.name
    )
