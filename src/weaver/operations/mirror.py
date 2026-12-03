"""Mirror a catalogue and selected items into another catalogue.

``mirror`` identifies the source catalogue. ``catalogue`` identifies the
destination. Weaver validates the plan, empties the destination targets, copies
the catalogue state and mirrors the selected items.

See https://docs.weaverstack.dev/reference/catalogue-tour/.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Mapping, Sequence

from ..dry_run import DryRunText
from ..errors import CommandError
from ..representation import ReportAlias
from ..workspaces import CATALOGUE_KIND, CatalogueRef, Workspace
from .workspace import operation_workspace

if TYPE_CHECKING:
    from ..catalogue.fork import ForkSource


@dataclass(frozen=True)
class MirrorPlan:
    workspace: Workspace
    source: CatalogueRef
    destination: CatalogueRef
    #: Logical items to rebind, in the grammar ``build`` uses.
    items: tuple[str, ...] = ()

    @property
    def target(self) -> str:
        return f"{CATALOGUE_KIND}/{self.destination.name}"

    @property
    def mapping(self) -> tuple[str, str]:
        return self.target, str(self.source)

    @property
    def remote(self) -> bool:
        """Whether the source catalogue is in another workspace."""

        return not self.source.is_local_to(self.workspace.workspace)

    def __str__(self) -> str:
        return f"{self.source} into {self.destination}"


@dataclass(frozen=True)
class MirrorItem:
    item: object
    source_target: str
    destination: str
    relations: tuple = ()
    programmables: tuple = ()
    #: Recorded ``_.Shortcut`` rows that Weaver recreates in the destination.
    shortcuts: tuple = ()
    #: The workspace the source item is in; ``None`` is the destination's.
    source_workspace: str | None = None

    @property
    def kind(self) -> str:
        return self.item.item_type

    @property
    def target(self) -> str:
        return f"{self.kind}/{self.destination}"

    @property
    def source(self) -> str:
        return f"{self.kind}/{self.source_target}"

    @property
    def mapping(self) -> tuple[str, str]:
        return self.target, self.source


@dataclass(frozen=True)
class ResolvedMirror:
    plan: MirrorPlan
    #: Whether the source catalogue holds a ``_.Mirror``.
    borrowed: bool = False
    #: Whether the source catalogue holds the lineage tables.
    graphed: bool = True
    items: tuple[MirrorItem, ...] = ()
    #: Final physical target for each logical item. Resolution completes before
    #: any writes so shortcut rebuilding does not depend on item order.
    bindings: Mapping[object, str] = field(default_factory=dict)
    #: Each selected item's source ``_.Installation`` row, which the fork copies
    #: and the mirror rebinds last.
    installations: Mapping[object, Mapping] = field(default_factory=dict)
    #: The source catalogue mapped onto this version's; ``None`` is this version's.
    fork: ForkSource | None = None
    #: The workspace of each unselected item a shortcut may read, where it is
    #: not the destination's.
    homes: Mapping[object, str] = field(default_factory=dict)
    #: The source catalogue's rows, by table, when it is in another workspace.
    #: Fabric names another Warehouse only within a workspace, so these are
    #: read before the plan and written as literals.
    copied_rows: Mapping[str, tuple] | None = None

    @property
    def workspace(self) -> Workspace:
        return self.plan.workspace

    @property
    def remote(self) -> bool:
        """Whether the source catalogue is in another workspace."""

        return self.plan.remote

    @property
    def source(self) -> CatalogueRef:
        return self.plan.source

    @property
    def destination(self) -> CatalogueRef:
        return self.plan.destination

    @property
    def mappings(self) -> tuple[tuple[str, str], ...]:
        """Return destination-source pairs in physical wipe order."""

        return (self.plan.mapping, *(item.mapping for item in self.items))

    @property
    def wiped(self) -> tuple[str, ...]:
        return tuple(target for target, _source in self.mappings)

    def describe(self) -> str:
        """The plan shown before the confirmation, in the dry run's frame."""

        from ..dry_run import render_plan

        return render_plan(mirror_frame(self, dry_run=False))

    def __str__(self) -> str:
        return str(self.plan)


@dataclass(frozen=True)
class MirrorResult(ReportAlias):
    workspace: str
    source_catalogue: str
    destination_catalogue: str
    wiped: tuple[str, ...]
    copied: Mapping[str, int] = field(default_factory=dict)
    #: Historical catalogue tables that Weaver rebuilds without copying rows.
    uncopied: tuple[str, ...] = ()
    items: tuple[str, ...] = ()
    mirrored: Mapping[str, Mapping] = field(default_factory=dict)
    status: str = "succeeded"

    @property
    def rows(self) -> int:
        return sum(self.copied.values())

    def to_mapping(self) -> dict:
        return {
            "workspace": self.workspace,
            "source_catalogue": self.source_catalogue,
            "destination_catalogue": self.destination_catalogue,
            "wiped": list(self.wiped),
            "copied": dict(self.copied),
            "uncopied": list(self.uncopied),
            "items": list(self.items),
            "mirrored": {item: dict(each) for item, each in self.mirrored.items()},
            "status": self.status,
        }


@dataclass(frozen=True)
class MirrorPreview(DryRunText, ReportAlias):
    """A checked mirror that changed nothing: what it would empty and rebuild."""

    plan: ResolvedMirror
    dry_run: bool = True

    def dry_run_frame(self) -> dict:
        """What the destination would hold, item by item."""

        return mirror_frame(self.plan)

    def to_mapping(self) -> dict:
        from ..catalogue.fork import copied_tables, uncopied_table_names

        resolved = self.plan
        return {
            "workspace": str(resolved.workspace.workspace),
            "source_catalogue": str(resolved.source),
            "destination_catalogue": str(resolved.destination),
            "wiped": list(resolved.wiped),
            "copied": [
                table.name
                for table in copied_tables(
                    borrowed=resolved.borrowed, graphed=resolved.graphed
                )
            ],
            "uncopied": list(uncopied_table_names()),
            "items": [
                {
                    "item": str(each.item),
                    "source": each.source,
                    "target": each.target,
                    "source_workspace": each.source_workspace,
                    "relations": [
                        str(relation.identity) for relation in each.relations
                    ],
                    "programmables": [str(identity) for identity in each.programmables],
                    "shortcuts": len(each.shortcuts),
                }
                for each in resolved.items
            ],
            "dry_run": True,
        }


def mirror_frame(resolved: ResolvedMirror, *, dry_run: bool = True) -> dict:
    """The shared plan structure for a mirror; see :mod:`weaver.dry_run`.

    Every destination is emptied before it is rebuilt. Nothing is counted in
    the destinations, so a dry run reads only what :func:`check_mirror` reads.
    """

    from ..declaration.model import LAKEHOUSE
    from ..dry_run import BORROWED, CREATED, DROPPED_DATA, KEPT

    source = str(resolved.source)
    items = [
        {
            "item": None,
            "target": f"{resolved.plan.target} (catalogue)",
            "groups": [
                {
                    "consequence": DROPPED_DATA,
                    "text": "everything in it, emptied first, with its load and "
                    "test history",
                },
                {
                    "consequence": CREATED,
                    "text": f"every item's rows, copied from {source}, with "
                    "their load progress, load and test status",
                },
                {
                    "consequence": KEPT,
                    "text": f"{source}, only read; its load and test history is "
                    "not copied",
                },
            ],
        }
    ]
    for each in resolved.items:
        groups: list[dict] = [
            {
                "consequence": DROPPED_DATA,
                "text": f"everything in {each.destination}, emptied first",
            }
        ]
        counted: dict[tuple[str, str], int] = {}
        for relation in each.relations:
            how = (
                f"as shortcuts to {each.source_target}"
                if each.kind == LAKEHOUSE and relation.is_pointer
                else f"as views over {each.source_target}"
            )
            key = (relation.declared, how)
            counted[key] = counted.get(key, 0) + 1
        groups.extend(
            {"consequence": BORROWED, "kind": kind, "count": count, "detail": how}
            for (kind, how), count in counted.items()
        )
        if each.shortcuts:
            groups.append(
                {
                    "consequence": BORROWED,
                    "kind": "shortcut",
                    "count": len(each.shortcuts),
                    "detail": "to other items, recreated",
                }
            )
        if each.kind != LAKEHOUSE:
            groups.append(
                {
                    "consequence": CREATED,
                    "text": "its procedures and functions, copied from "
                    f"{each.source_target}",
                }
            )
        where = (
            f" in workspace {each.source_workspace}" if each.source_workspace else ""
        )
        groups.append(
            {"consequence": KEPT, "text": f"{each.source}{where}, which is only read"}
        )
        items.append(
            {"item": str(each.item), "target": each.destination, "groups": groups}
        )
    return {
        "command": "Mirror",
        "workspace": str(resolved.workspace.workspace),
        "items": items,
        "dry_run": dry_run,
        "next": (
            "Run weaver mirror without --dry-run to mirror; --yes skips the "
            "confirmation."
            if dry_run
            else None
        ),
    }


def plan_mirror(
    items: str | Sequence[str] | None = None,
    *,
    no_item: bool = False,
    workspace: str | None = None,
    catalogue: str | None = None,
    mirror: str | None = None,
    environment: str | None = None,
    workspace_config: str | Path | None = None,
    session=None,
) -> MirrorPlan:
    """Resolve source, destination and selected items without reading Fabric."""

    if items is not None and no_item:
        raise CommandError("mirror takes items or no_item=True, not both")

    base = operation_workspace(
        "mirror",
        workspace=workspace,
        environment=environment,
        workspace_config=workspace_config,
        session=session,
        # ``catalogue:`` changes role when ``mirror:`` is present.
        needs_catalogue=False,
    )
    source, destination = _resolved_pair(base, catalogue=catalogue, mirror=mirror)
    _refuse_unusable_pair(source, destination, base)
    if source.is_local_to(base.workspace):
        source = source.local
    else:
        source = CatalogueRef(workspace=source.owner(base.workspace), name=source.name)
    destination = destination.local
    resolved = replace(
        base, catalogue=f"{CATALOGUE_KIND}/{destination.name}", mirror=source
    )
    return MirrorPlan(
        workspace=resolved,
        source=source,
        destination=destination,
        items=_selected_items(items, no_item, resolved),
    )


def check_mirror(
    plan: MirrorPlan, *, session=None, read_rows: bool = True
) -> ResolvedMirror:
    """Validate the plan against the source catalogue without changing Fabric.

    A source in another workspace is copied from rows read here, over TDS.
    ``read_rows=False`` leaves them unread, for a dry run that only shows the
    plan; such a check cannot be mirrored.
    """

    from ..catalogue.connection import catalogue_connection
    from ..catalogue.state import catalogue_for
    from ..sessions.host import use_or_create_session

    with use_or_create_session(session, workspace=plan.workspace) as opened:
        connection = catalogue_connection(opened, _source_workspace(plan))
        fork = _prove_source(plan, connection)
        catalogue = (
            catalogue_for(opened, _source_workspace(plan)) if plan.items else None
        )
        from ..catalogue.fork import OPTIONAL_TABLES

        graphed = all(table.name in fork.columns for table in OPTIONAL_TABLES)
        resolved = resolve_mirror(
            plan, catalogue, borrowed=fork.borrowed, graphed=graphed
        )
        if fork.legacy_installation and plan.remote:
            raise CommandError(
                f"The catalogue in {plan.source} records no Fabric item IDs. "
                f"Build an item into it with this Weaver version, then mirror it."
            )
        if fork.legacy_installation:
            fork = _upgraded_identities(plan, fork, connection, session=opened)
        else:
            _verify_source_identities(resolved, session=opened)
        if not plan.remote or not read_rows:
            return replace(resolved, fork=fork)
        from ..catalogue.fork import read_copied_rows
        from ..sql.pool import DEFAULT_MAX_CONNECTIONS

        rows = read_copied_rows(
            connection,
            fork,
            graphed=graphed,
            map_reads=lambda statements, read: opened.map_discovery(
                statements, read, workers=DEFAULT_MAX_CONNECTIONS
            ),
        )
        return replace(resolved, fork=fork, copied_rows=rows)


def _verify_source_identities(resolved: "ResolvedMirror", *, session) -> None:
    """Refuse a selected item whose source installation names a replaced item.

    Runs before anything is emptied. Installations of unselected items are not
    read.
    """

    from ..catalogue.installation import verify_installations

    by_workspace: dict[str | None, list] = {}
    for each in resolved.items:
        row = resolved.installations.get(each.item)
        if row is not None:
            by_workspace.setdefault(each.source_workspace, []).append(row)
    for workspace, rows in by_workspace.items():
        where = (
            resolved.workspace
            if workspace is None
            else replace(resolved.workspace, workspace=workspace)
        )
        verify_installations(rows, resolver=session.resolver(where))


def _upgraded_identities(plan: MirrorPlan, fork, connection, *, session):
    """Verify every installation a legacy source records, as Build's upgrade does."""

    from types import SimpleNamespace

    from ..catalogue.builtin import BUILTIN_ITEM
    from ..catalogue.installation import resolve_installations
    from ..catalogue.reader import read_table
    from ..catalogue.tables import INSTALLATION

    rows = [
        row
        for row in read_table(connection, INSTALLATION)
        if (row["item_type"], row["item_name"])
        != (BUILTIN_ITEM.item_type, BUILTIN_ITEM.item_name)
    ]
    upgrade = {"columns": dict.fromkeys(fork.legacy_installation)}
    resolve_installations(
        SimpleNamespace(installation_upgrade=upgrade),
        rows,
        resolver=session.resolver(plan.workspace),
    )
    return replace(fork, identities=tuple(upgrade["resolved"]))


def resolve_mirror(
    plan: MirrorPlan, catalogue, *, borrowed: bool = False, graphed: bool = True
) -> ResolvedMirror:
    """Settle a plan against the source catalogue; ``None`` selects no items."""

    items = _resolved_items(plan, catalogue) if plan.items else ()
    resolved = ResolvedMirror(
        plan=plan,
        borrowed=borrowed,
        graphed=graphed,
        items=items,
        bindings=_final_bindings(plan, catalogue, items),
        installations=_installations(catalogue, items),
        homes=_unselected_homes(plan, catalogue, items),
    )
    _refuse_unsafe(resolved)
    return resolved


def _unselected_homes(plan: MirrorPlan, catalogue, items) -> dict:
    """The workspace of each item this run does not move, where not the destination's."""

    from ..catalogue.tables import INSTALLATION
    from ..declaration.model import WeaverItemId

    if catalogue is None:
        return {}
    moved = {(each.item.item_type, each.item.item_name) for each in items}
    return {
        WeaverItemId(*key): workspace
        for key, workspace in _homes(plan, catalogue.table_rows(INSTALLATION)).items()
        if key not in moved
    }


def _installations(catalogue, items) -> dict:
    from ..catalogue.tables import INSTALLATION

    wanted = {(each.item.item_type, each.item.item_name): each.item for each in items}
    found = {}
    for row in catalogue.table_rows(INSTALLATION) if catalogue and items else ():
        key = (str(row.get("item_type")), str(row.get("item_name")))
        if key in wanted:
            found.setdefault(wanted[key], dict(row))
    return found


def _final_bindings(plan: MirrorPlan, catalogue, items) -> dict:
    """Resolve shortcut targets before any destination is emptied."""

    from ..catalogue.builtin import BUILTIN_ITEM
    from ..catalogue.tables import INSTALLATION
    from ..declaration.model import WeaverItemId

    bound = {
        WeaverItemId(
            str(row.get("item_type") or ""), str(row.get("item_name") or "")
        ): str(row.get("target_name") or "")
        for row in (catalogue.table_rows(INSTALLATION) if catalogue else ())
    }
    # The fork excludes the destination catalogue's build-owned Installation row.
    bound[BUILTIN_ITEM] = plan.destination.name
    bound.update({each.item: each.destination for each in items})
    return {item: name for item, name in bound.items() if name}


def mirror(
    items: str | Sequence[str] | None = None,
    *,
    no_item: bool = False,
    plan: MirrorPlan | ResolvedMirror | None = None,
    workspace: str | None = None,
    catalogue: str | None = None,
    mirror: str | None = None,
    environment: str | None = None,
    workspace_config: str | Path | None = None,
    dry_run: bool = False,
    session=None,
) -> MirrorResult | MirrorPreview:
    """Fork another catalogue's installed state into this workspace.

    ``items`` are the logical items to rebind, written the way ``build`` writes
    them: ``Warehouse/Model`` or ``Warehouse/Model=Warehouse/Model_Dev``. Naming
    none selects every item the workspace configuration declares, and
    ``no_item=True`` selects none, which forks the catalogue and stops.

    ``mirror`` names the source catalogue and ``catalogue`` the destination, the
    same roles as workspace configuration. A
    :class:`ResolvedMirror` as ``plan`` is acted on as it stands; a
    :class:`MirrorPlan` goes through :func:`check_mirror` first.

    ``dry_run=True`` stops after that check and returns a
    :class:`MirrorPreview`; nothing is planned for execution or written.
    """

    forking = plan if isinstance(plan, ResolvedMirror) else None
    if forking is None:
        forking = check_mirror(
            plan
            or plan_mirror(
                items,
                no_item=no_item,
                workspace=workspace,
                catalogue=catalogue,
                mirror=mirror,
                environment=environment,
                workspace_config=workspace_config,
                session=session,
            ),
            session=session,
            read_rows=not dry_run,
        )
    if dry_run:
        return MirrorPreview(forking)
    if forking.plan.remote and forking.copied_rows is None:
        raise CommandError(
            f"The mirror of {forking.plan.source} was checked without reading its "
            "rows. Check it again with check_mirror, then mirror it."
        )
    from ..catalogue.fork import uncopied_table_names
    from ..sessions.host import use_or_create_session

    resolved = forking.workspace
    with use_or_create_session(session, workspace=resolved) as opened:
        with opened.task("Mirror", str(forking)):
            from ..mirror_plan import mirror_mutation_plan

            with opened.step("Planning the mirror"):
                plan, payloads, mirrored = mirror_mutation_plan(forking, session=opened)
            with opened.step("Mirroring"):
                report = opened.execute_mutation(plan, payloads)
            failed = [
                f"{result.action_id}: {result.error or result.status}"
                for result in report.results
                if result.status != "succeeded"
            ]
            if failed:
                raise CommandError(
                    "the mirror did not complete, and no item was bound to an "
                    "incomplete destination: " + "; ".join(failed[:20])
                )
            copied = _copied(resolved, forking, session=opened)

    return MirrorResult(
        workspace=str(resolved.workspace),
        source_catalogue=str(forking.source),
        destination_catalogue=str(forking.destination),
        wiped=forking.wiped,
        copied=copied,
        uncopied=uncopied_table_names(),
        items=tuple(sorted(mirrored)),
        mirrored=mirrored,
    )


def _copied(workspace: Workspace, forking: ResolvedMirror, *, session) -> dict:
    """Count the rows the fork copied, in one query."""

    from ..catalogue.fork import copied_tables
    from ..targets import WarehouseTarget

    sql = session.sql_executor(
        WarehouseTarget(forking.destination.item), workspace=workspace
    )
    rows = sql.query(
        _count_statement(borrowed=forking.borrowed, graphed=forking.graphed)
    )
    counted = {str(row["Table"]): int(row["Rows"]) for row in rows}
    return {
        table.name: counted.get(table.name, 0)
        for table in copied_tables(borrowed=forking.borrowed, graphed=forking.graphed)
    }


def _resolved_pair(
    base: Workspace, *, catalogue: str | None, mirror: str | None
) -> tuple[CatalogueRef, CatalogueRef]:
    """Resolve the source and destination catalogue roles.

    In workspace configuration, ``catalogue:`` identifies the source unless
    ``mirror:`` is set. With ``mirror:``, ``catalogue:`` identifies the
    destination.
    """

    configured = base.catalogue_ref if base.catalogue else None
    named_source = CatalogueRef.parse(mirror) if mirror is not None else None
    named_destination = (
        _local_destination(catalogue, base) if catalogue is not None else None
    )

    source = named_source or base.mirror or configured
    if source is None:
        raise CommandError(
            "mirror needs a source catalogue. Name it with "
            f"--mirror {CATALOGUE_KIND}/<name>, or set mirror: in workspace "
            "configuration."
        )

    destination = named_destination
    if destination is None and base.mirror is not None:
        destination = configured
    if destination is None:
        raise CommandError(
            "mirror needs a destination catalogue. Use "
            f"--catalogue {CATALOGUE_KIND}/<name>."
        )
    return source, destination


def _local_destination(catalogue: str, base: Workspace) -> CatalogueRef:
    parsed = CatalogueRef.parse(catalogue)
    if not parsed.is_local_to(base.workspace):
        raise CommandError(
            f"{parsed} is in workspace {parsed.owner(base.workspace)}. The "
            f"destination catalogue must be in workspace {base.workspace}."
        )
    return CatalogueRef(workspace=base.workspace, name=parsed.name)


def _refuse_unusable_pair(
    source: CatalogueRef, destination: CatalogueRef, base: Workspace
) -> None:
    if (
        source.is_local_to(base.workspace)
        and source.name.casefold() == destination.name.casefold()
    ):
        raise CommandError(
            f"{destination} is both the source and destination catalogue. mirror "
            "empties the destination before copying catalogue state. Use a "
            "different destination with "
            f"--catalogue {CATALOGUE_KIND}/<name>."
        )


def _selected_items(items, no_item: bool, workspace: Workspace) -> tuple[str, ...]:
    if no_item:
        return ()
    if items is None:
        return tuple(str(item) for item in workspace.configured_items)
    return (items,) if isinstance(items, str) else tuple(items)


def _prove_source(plan: MirrorPlan, connection):
    """Map the source catalogue onto this version's; it may be an older one."""

    from ..catalogue.fork import project_source
    from ..errors import WeaverError

    try:
        shape = connection.shape()
    except WeaverError as exc:
        raise CommandError(f"mirror could not read {plan.source}: {exc}") from exc
    if not shape:
        raise CommandError(
            f"{plan.source} does not contain a Weaver catalogue. Name the "
            "Warehouse that holds the Weaver catalogue."
        )
    return project_source(shape, source=str(plan.source))


def _source_workspace(plan: MirrorPlan) -> Workspace:
    return replace(
        plan.workspace,
        workspace=plan.source.owner(plan.workspace.workspace),
        catalogue=f"{CATALOGUE_KIND}/{plan.source.name}",
    )


def _resolved_items(plan: MirrorPlan, catalogue) -> tuple[MirrorItem, ...]:
    """Resolve selected items from the intact source catalogue."""

    from ..build_bundle.targets import parse_build_item
    from ..catalogue.borrow import borrowable, executable
    from ..catalogue.tables import INSTALLATION
    from ..declaration.model import LAKEHOUSE
    from ..installed import installed_shortcuts

    rows = catalogue.table_rows(INSTALLATION)
    installed = {
        (str(row.get("item_type")), str(row.get("item_name"))): str(
            row.get("target_name") or ""
        )
        for row in rows
    }
    homes = _homes(plan, rows)
    recorded = installed_shortcuts(catalogue)
    resolved = []
    for written in plan.items:
        binding = parse_build_item(written, workspace=plan.workspace)
        item = binding.item
        registered = {
            identity: document
            for identity, document in catalogue.registered.items()
            if identity.item == item
        }
        source_workspace = homes.get((item.item_type, item.item_name))
        if source_workspace is not None and item.item_type != LAKEHOUSE:
            raise CommandError(
                f"{item} is in workspace {source_workspace}. A mirrored "
                f"{item.item_type} borrows through Views, which read only their "
                f"own workspace. Mirror {item} in workspace {source_workspace}, "
                "or select only Lakehouse items."
            )
        resolved.append(
            MirrorItem(
                item=item,
                source_workspace=source_workspace,
                source_target=_installed_target(installed, item),
                destination=binding.target.item.name,
                relations=borrowable(registered, kind=item.item_type),
                programmables=executable(registered),
                shortcuts=tuple(
                    shortcut
                    for shortcut in recorded
                    if shortcut.destination.item == item
                ),
            )
        )
    _refuse_repeated_items(resolved)
    return _in_producer_order(resolved, recorded)


def _homes(plan: MirrorPlan, rows) -> dict[tuple[str, str], str]:
    """Each installed item's workspace, where it is not the destination's.

    An Installation that names no workspace is in the source catalogue's.
    """

    origin = plan.source.owner(plan.workspace.workspace)
    here = plan.workspace.workspace.casefold()
    homes = {}
    for row in rows:
        workspace = str(row.get("workspace_name") or "") or origin
        if workspace.casefold() != here:
            homes[(str(row.get("item_type")), str(row.get("item_name")))] = workspace
    return homes


def _refuse_repeated_items(items: Sequence[MirrorItem]) -> None:
    seen: dict[str, MirrorItem] = {}
    for each in items:
        name = str(each.item)
        first = seen.get(name)
        if first is not None:
            raise CommandError(
                f"mirror was given {name} twice, for {first.target} and "
                f"{each.target}. Name each item once."
            )
        seen[name] = each


def _in_producer_order(items, shortcuts) -> tuple[MirrorItem, ...]:
    """Order selected items with shortcut producers before consumers.

    Recorded shortcuts, not command-line order, establish dependencies. Unrelated
    items retain their requested order.
    """

    from ..graph import Graph

    by_name = {str(each.item): each for each in items}
    given = {name: position for position, name in enumerate(by_name)}
    edges = []
    for shortcut in shortcuts:
        if not shortcut.is_logical or shortcut.target_item is None:
            continue
        producer, consumer = str(shortcut.target_item), str(shortcut.destination.item)
        if producer != consumer and producer in by_name and consumer in by_name:
            edges.append((producer, consumer))
    ordered = Graph(by_name, edges).order(key=given.get)
    return tuple(by_name[name] for name in ordered)


def _installed_target(installed: Mapping[tuple, str], item) -> str:
    target = installed.get((item.item_type, item.item_name))
    if not target:
        raise CommandError(
            f"the catalogue records no installation for {item}, so there is "
            "nothing to mirror. Fork a catalogue that has one, or build the "
            "item first."
        )
    return target


def _refuse_mirrored_source(resolved: ResolvedMirror) -> None:
    """Enforce the one-hop limit when rebinding items.

    ``_.Mirror`` records one hop. Rebinding from a mirrored catalogue would put
    the rows two catalogues away. A catalogue-only fork may copy the rows as they
    stand.
    """

    if not resolved.borrowed or not resolved.items:
        return
    named = ", ".join(str(each.item) for each in resolved.items)
    raise CommandError(
        f"{resolved.source} is already a mirrored catalogue. Mirror {named} from "
        "their source catalogue."
    )


def _refuse_unsafe(resolved: ResolvedMirror) -> None:
    """Require distinct physical outputs that do not overlap any input."""

    _refuse_mirrored_source(resolved)
    for each in resolved.items:
        _recreatable(each, bindings=resolved.bindings, homes=resolved.homes)

    # Physical identity is kind plus name; different item kinds may share a name.
    # The destination catalogue is also an output and must remain distinct.
    emptied: dict[tuple[str, str], str] = {}
    whose: dict[tuple[str, str], str] = {}
    for kind, name, label, claimant in (
        (
            CATALOGUE_KIND,
            resolved.destination.name,
            resolved.plan.target,
            "the destination catalogue",
        ),
        *(
            (each.kind, each.destination, each.target, str(each.item))
            for each in resolved.items
        ),
    ):
        key = (kind, name.casefold())
        if key in emptied:
            raise CommandError(
                f"mirror would empty {label} for both {whose[key]} and "
                f"{claimant}. Each is rebuilt on its own, so give each a "
                "destination of its own."
            )
        emptied[key] = label
        whose[key] = claimant

    # Only a source in this workspace can be the same item as a destination.
    read = (
        {}
        if resolved.remote
        else {(CATALOGUE_KIND, resolved.source.name.casefold()): str(resolved.source)}
    )
    for each in resolved.items:
        if each.source_workspace is None:
            read.setdefault((each.kind, each.source_target.casefold()), each.source)

    collision = sorted(set(read) & set(emptied))
    if collision:
        raise CommandError(
            "mirror reads and empties "
            + ", ".join(emptied[name] for name in collision)
            + " in the same run. Name a destination this run does not read from."
        )


def _count_statement(*, borrowed: bool, graphed: bool = True) -> str:
    """Count all copied tables with one Warehouse query."""

    from ..catalogue.fork import copied_tables
    from ..catalogue.tables import CATALOGUE_SCHEMA
    from ..catalogue.tsql import identifier, literal

    return "\nunion all\n".join(
        f"select {literal(table.name)} as [Table], count(*) as [Rows] "
        f"from {identifier(CATALOGUE_SCHEMA)}.{identifier(table.name)}"
        for table in copied_tables(borrowed=borrowed, graphed=graphed)
    )


def _recreatable(each: MirrorItem, *, bindings, homes=None) -> tuple:
    """Resolve shortcuts and reject unsupported forms before physical writes.

    ``homes`` gives the workspace of each item this run does not move, where it
    is not the destination's.
    """

    from ..catalogue.shortcuts import UnresolvedShortcut, recreatable, unsupported

    try:
        found = recreatable(
            each.shortcuts,
            item=each.item,
            bindings=bindings,
            homes=homes or {},
            origin=each.source_workspace,
        )
    except UnresolvedShortcut as exc:
        raise CommandError(
            f"mirror cannot reconstruct shortcuts in {each.target}: {exc}. Mirror "
            "the target item in the same run, or build this item instead."
        ) from exc
    for pointer in found:
        why = unsupported(pointer, kind=each.kind)
        if why is not None:
            raise CommandError(
                f"mirror cannot recreate {pointer.destination} in {each.target}: {why}"
            )
    return found


def mirrored_source(
    catalogue, *, workspace: Workspace, session, operation: str, tables, history=False
):
    """Return the source catalogue used for mirrored runtime state.

    Return ``None`` when ``_.Mirror`` is empty. Otherwise the workspace must name
    the source because copied load status is only a snapshot.
    """

    from ..catalogue.state import catalogue_for

    if not catalogue.mirrors:
        return None
    if workspace.mirror is None:
        raise CommandError(
            f"{operation} needs the source catalogue for mirrored objects. Set "
            f"mirror: {CATALOGUE_KIND}/<name> in workspace configuration."
        )
    return catalogue_for(
        session,
        _mirrored_workspace(workspace),
        tables=tables,
        load_history=history,
        log_targets=_source_targets(catalogue) if history else None,
    )


def _source_targets(catalogue) -> dict:
    """Where the source logged each mirrored object's runs, by object.

    The source catalogue is read without its ``_.Installation``; ``_.Mirror``
    names the source target, of the object's own item type.
    """

    from ..catalogue.tables import MIRROR

    return {
        (
            item.item_type.casefold(),
            item.item_name.casefold(),
            str(row.get("schema_name") or ""),
            str(row.get("object_name") or ""),
        ): (item.item_type, str(row.get("source_target_name") or ""))
        for item, tables in catalogue.rows.items()
        for row in tables.get(MIRROR.name, ())
    }


def _mirrored_workspace(workspace: Workspace) -> Workspace:
    return replace(
        workspace,
        workspace=workspace.mirror.owner(workspace.workspace),
        catalogue=f"{CATALOGUE_KIND}/{workspace.mirror.name}",
    )
