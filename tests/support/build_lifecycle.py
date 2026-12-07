"""Several Builds in sequence over one in-memory estate.

The public ``weaver.build`` runs whole, through the real planner and the real
mutation executor, against a :class:`~weaver.sessions.testing.TestSession`.
Two seams stand in for Fabric. ``read_build_state`` answers from this estate,
and each physical executor records the action and succeeds, or fails where a
test asks it to.

What a Build did is then applied to the estate from the facts its plan
declared, never from what this module expects: each succeeded action's
``target_changes`` add or remove physical objects, the runtime-state payloads
the ``runtime_state`` executor was handed write ``_.LoadStatus``,
``_.Bookmark`` and ``_.TestStatus`` rows, certification withdraws and
publishes Registry rows as the envelope says, and a materialised mirror leaves
``_.Mirror``. The next Build reads what this one left.

Data is a label per physical table or folder: ``loaded`` once :meth:`load`
has run, ``empty`` when a Build has just created it. A Build that drops and
recreates an object turns ``loaded`` into ``empty``, which is what data loss
looks like here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from weaver.catalogue.tables import (
    BOOKMARK,
    BOOKMARK_SENTINEL_TEXT,
    LOAD_STATUS,
    MIRROR,
    REGISTRY,
    SUCCEEDED,
    TABLE_DICTIONARY,
    TEST_STATUS,
)
from weaver.catalogue.tables import table as catalogue_table
from weaver.declaration.model import WeaverItemId

WORKSPACE = "Analytics"
CATALOGUE = "Warehouse/Weaver"
CATALOGUE_TARGET = "Weaver"
#: A bookmark a load left: anything but the sentinel a rebuild writes.
LOADED_BOOKMARK = "2026-01-01 00:00:00.000000"

#: Inventory fields, by the object kind a target change names.
_KINDS = {
    "schema": "schemas",
    "folder_schema": "folder_schemas",
    "table": "tables",
    "view": "views",
    "folder": "folders",
    "file": "files",
    "stored_procedure": "procedures",
    "runtime_reference": "runtime_references",
}
_HOLDS_DATA = {"tables", "folders"}
#: Which tables and folders are OneLake shortcuts, as a mirror leaves them.
_SHORTCUTS = {"shortcut_tables", "shortcut_folders"}


def _key(table, row: Mapping) -> tuple:
    return tuple(
        str(row.get(name)).casefold() if row.get(name) is not None else None
        for name in table.key
    )


class Failing(Exception):
    """The failure a test injects into one action."""


@dataclass
class Step:
    """One Build and what it left."""

    result: Any
    plan: Any = None
    calls: list[str] = field(default_factory=list)
    statuses: dict[str, str] = field(default_factory=dict)
    error: BaseException | None = None
    dropped: set[str] = field(default_factory=set)
    created: set[str] = field(default_factory=set)
    asked: list[tuple[str, ...]] = field(default_factory=list)
    #: The build datetime the executors were given.
    instant: str | None = None
    #: The command line's exit code and output, when it ran.
    cli: dict | None = None
    #: The lines the Build reported, as a console prints them.
    reported: list[str] = field(default_factory=list)
    #: The payload each executed action was handed.
    payloads: dict[str, bytes | None] = field(default_factory=dict)

    @property
    def envelope(self) -> dict:
        from weaver.mutation.serialization import thaw_value

        return thaw_value(self.plan.build_envelope) if self.plan is not None else {}

    @property
    def selection(self):
        return self.result.selection

    def rebuilt(self) -> set[str]:
        """Authored objects this Build dropped and created again: data lost."""

        return self.dropped & self.created


class Lifecycle:
    """One project folder, one catalogue, one workspace, and Builds over them."""

    def __init__(
        self,
        root: Path,
        files: Mapping[str, str],
        monkeypatch,
        *,
        targets: Mapping[str, str],
    ) -> None:
        self.root = root
        self.files = dict(files)
        self.targets = dict(targets)
        self.monkeypatch = monkeypatch
        #: Catalogue rows by item and table, in their internal form.
        self.rows: dict[WeaverItemId, dict[str, list[dict]]] = {}
        #: Each physical target's inventory, as sets of names.
        self.physical: dict[str, dict[str, set[str]]] = {}
        #: ``(target, area, folded name)`` of each table or folder holding data.
        self.contents: dict[tuple[str, str, str], str] = {}
        self.builds: list[Step] = []
        import weaver
        from weaver.sessions.testing import TestSession

        # Each Build patches these again; every patch wraps the originals.
        self._execute = TestSession.execute_mutation
        self._build = weaver.build
        self._write()

    # --- the project ----------------------------------------------------------

    def _write(self) -> None:
        import shutil

        if self.root.exists():
            shutil.rmtree(self.root)
        for relative, text in self.files.items():
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def edit(self, relative: str, text: str | None) -> None:
        """Change, add or (with ``None``) remove one project file."""

        if text is None:
            self.files.pop(relative)
        else:
            self.files[relative] = text
        self._write()

    @property
    def items(self) -> list[str]:
        return [f"{item}={item.split('/')[0]}/{t}" for item, t in self.targets.items()]

    # --- what the Build reads ---------------------------------------------------

    def _inventory(self, binding):
        from weaver.build_bundle.prune import TargetInventory

        target = binding.to_bound_target()
        held = self.physical.get(target.item_name, {})
        return TargetInventory(
            target_id=target.id,
            kind=target.kind,
            target_name=target.item_name,
            **{
                name: tuple(sorted(held.get(name, ())))
                for name in sorted(set(_KINDS.values()) | _SHORTCUTS)
            },
        )

    def catalogue(self):
        from weaver.catalogue.state import Catalogue
        from weaver.catalogue.tables import PROJECTED_TABLES

        present = self.physical.get(CATALOGUE_TARGET, {}).get("tables", set())
        materialised = frozenset(
            table.name
            for table in (*PROJECTED_TABLES, MIRROR, BOOKMARK, LOAD_STATUS, TEST_STATUS)
            if f"_.{table.name}" in present or table == MIRROR
        )
        return Catalogue(
            rows={
                item: {name: tuple(rows) for name, rows in tables.items()}
                for item, tables in self.rows.items()
            },
            materialised=materialised,
        )

    def state(self, bindings, **_):
        from weaver.build_bundle.workflow import BuildState

        return BuildState(
            catalogue=self.catalogue(),
            target_inventories={
                binding.item: self._inventory(binding) for binding in bindings.entries
            },
        )

    def table_rows(self, name: str) -> list[dict]:
        return [row for tables in self.rows.values() for row in tables.get(name, ())]

    # --- one Build ---------------------------------------------------------------

    def build(
        self,
        *,
        fail: Callable[[str], bool] | None = None,
        cli: Iterable[str] | None = None,
        answer: bool | None = None,
        items: Iterable[str] | None = None,
        **options,
    ) -> Step:
        """Run one Build and apply what it did.

        ``fail`` names the actions that fail. ``cli`` runs the command line
        instead of the Python API, with these extra arguments. ``answer`` is
        the confirmation an interactive person gives; ``None`` is no terminal.
        ``items`` narrows the Build to those logical items.
        """

        step = Step(result=None)
        session, planned = self._session(step, fail)
        chosen = [
            entry
            for entry in self.items
            if items is None or entry.split("=")[0] in set(items)
        ]
        try:
            if cli is None:
                if answer is not None:
                    options.setdefault(
                        "confirm",
                        lambda objects: step.asked.append(tuple(objects)) or answer,
                    )
                step.result = self._build(
                    str(self.root),
                    items=chosen,
                    workspace=WORKSPACE,
                    catalogue=CATALOGUE,
                    session=session,
                    **options,
                )
            else:
                step.result = self._cli(session, list(cli), answer, step, chosen)
        except Exception as error:  # noqa: BLE001 - the test reads it
            step.error = error
        if planned:
            step.plan = planned[-1]
        elif step.result is not None and getattr(step.result, "preview", None):
            step.plan = step.result.preview.plan
        report = getattr(step.result, "installation_report", None)
        self._settle(step, report)
        return step

    def install(self, bundle, *, fail: Callable[[str], bool] | None = None) -> Step:
        """Install a bundle a bundle-only Build wrote, and apply what it did."""

        from weaver.operations.install import install

        step = Step(result=None)
        session, planned = self._session(step, fail)
        try:
            step.result = install(bundle, session=session)
        except Exception as error:  # noqa: BLE001 - the test reads it
            step.error = error
        if planned:
            step.plan = planned[-1]
        self._settle(step, step.result)
        return step

    def _settle(self, step: Step, report) -> None:
        if report is not None:
            step.statuses = {a.action_id: a.status for a in report.action_results()}
            self._apply(step)
        self.builds.append(step)

    def _session(self, step: Step, fail):
        """A Session whose executors record each action and fail those named."""

        import weaver.build_bundle as build_bundle
        import weaver.operations.build as operation
        from weaver.build_bundle.executors import default_executors
        from weaver.catalogue.runtime_state import read_invalidation
        from weaver.sessions.testing import TestSession
        from weaver.store import FilesystemStore
        from weaver.workspaces import Workspace

        from .sessions import given_session

        lifecycle = self
        planned = []

        class Recorded:
            def __init__(self, name):
                self.name = name

            def execute(self, action, payload, context):
                step.calls.append(action.id)
                step.payloads[action.id] = payload
                step.instant = context.build_datetime
                if fail is not None and fail(action.id):
                    raise Failing(f"{action.id} failed")
                if self.name == "runtime_state":
                    lifecycle._runtime_state(read_invalidation(payload), context)
                return None

        executors = {name: Recorded(name) for name in default_executors()}
        execute = self._execute

        def executing(session, plan, payloads=None, **kwargs):
            planned.append(plan)
            return execute(session, plan, payloads, executors=executors, **kwargs)

        self.monkeypatch.setattr(TestSession, "execute_mutation", executing)
        self.monkeypatch.setattr(operation, "_preflight", lambda *a, **k: None)
        self.monkeypatch.setattr(build_bundle, "read_build_state", self._read)
        workspace = Workspace(workspace=WORKSPACE, catalogue=CATALOGUE)
        session = given_session(
            workspace=workspace,
            store=FilesystemStore(),
            lakehouses=tuple(
                t for i, t in self.targets.items() if i.startswith("Lakehouse/")
            ),
            warehouses=(CATALOGUE_TARGET,)
            + tuple(t for i, t in self.targets.items() if i.startswith("Warehouse/")),
        )
        session.report = step.reported.extend
        # Fabric's SQL endpoint sync is not modelled: the refresh is skipped.
        session._resolver.start_sql_endpoint_refresh = lambda *a, **k: {
            "skipped": True,
            "reason": "not modelled",
        }
        return session, planned

    def _read(self, bindings, **kwargs):
        return self.state(bindings, **kwargs)

    def _cli(self, session, arguments, answer, step, items):
        """The command line, with the session and terminal it would have."""

        import contextlib
        import importlib
        import io
        import sys

        import weaver

        main = importlib.import_module("weaver_cli.main")

        @contextlib.contextmanager
        def running(_args, _workspace):
            yield session

        captured = {}
        build = self._build

        def recording(*args, **kwargs):
            captured["result"] = build(*args, **kwargs)
            return captured["result"]

        self.monkeypatch.setattr(main, "_running_session", running)
        self.monkeypatch.setattr(weaver, "build", recording)
        tty = answer is not None
        self.monkeypatch.setattr("weaver_cli.interaction._isatty", lambda _s: tty)
        stdin = io.StringIO("y\n" if answer else "n\n")
        self.monkeypatch.setattr(sys, "stdin", stdin)
        out, err = io.StringIO(), io.StringIO()
        argv = [
            "build",
            str(self.root),
            *(f"--item={item}" for item in items),
            f"--workspace={WORKSPACE}",
            f"--catalogue={CATALOGUE}",
            *arguments,
        ]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main.main(argv)
        step.cli = {"code": code, "stdout": out.getvalue(), "stderr": err.getvalue()}
        return captured.get("result")

    # --- applying what the Build declared ----------------------------------------

    def _runtime_state(self, intent, context) -> None:
        from weaver.tokens import BUILD_DATETIME_TOKEN

        establishment, invalidation = intent

        def resolved(value):
            if value == BUILD_DATETIME_TOKEN:
                return context.build_datetime
            return value

        for one in establishment:
            table = catalogue_table(one.table)
            for row in one.rows:
                row = {key: resolved(value) for key, value in row.items()}
                self._merge(table, row)
        for one in invalidation:
            table = catalogue_table(one.table)
            for row in one.rows:
                self._delete(table, row)

    def _scoped(self, row) -> dict[str, list[dict]]:
        item = WeaverItemId(str(row["item_type"]), str(row["item_name"]))
        return self.rows.setdefault(item, {})

    def _merge(self, table, row) -> None:
        rows = self._scoped(row).setdefault(table.name, [])
        key = _key(table, row)
        for index, existing in enumerate(rows):
            if _key(table, existing) == key:
                rows[index] = {**existing, **row}
                return
        rows.append(dict(row))

    def _delete(self, table, row) -> None:
        rows = self._scoped(row).get(table.name, [])
        key = _key(table, row)
        rows[:] = [existing for existing in rows if _key(table, existing) != key]

    def _apply(self, step: Step) -> None:
        envelope = step.envelope
        succeeded = {a for a, status in step.statuses.items() if status == "succeeded"}
        targets = {target.id: target for target in step.plan.targets}
        for target_id, changes in envelope.get("target_changes", {}).items():
            name = targets[target_id].item_name
            held = self.physical.setdefault(name, {})
            for change in changes:
                if change["action_id"] not in succeeded:
                    continue
                kind = _KINDS.get(change["object_kind"])
                if kind is None:
                    continue
                key = (name, kind, change["name"].casefold())
                folded = {value.casefold(): value for value in held.get(kind, set())}
                if change["effect"] == "remove":
                    held.setdefault(kind, set()).discard(
                        folded.get(change["name"].casefold(), change["name"])
                    )
                    if kind in _HOLDS_DATA and self.contents.pop(key, None):
                        step.dropped.add(f"{name}:{change['name']}")
                else:
                    copied = change["action_id"].startswith("materialise-")
                    if copied:
                        # Materialising replaces the mirror's shortcut or
                        # wrapper View with the object itself.
                        for borrowed in (*_SHORTCUTS, "views"):
                            held.get(borrowed, set()).discard(
                                folded.get(change["name"].casefold(), change["name"])
                            )
                    held.setdefault(kind, set()).add(change["name"])
                    if kind in _HOLDS_DATA:
                        self.contents[key] = "copied" if copied else "empty"
                        step.created.add(f"{name}:{change['name']}")
        certification = envelope.get("certification", {})
        withdrawn = set(certification.get("withdraw_before_work", ()))
        if "catalogue-before-build" in succeeded:
            self._registry(lambda identity: identity not in withdrawn)
            # An UPDATE: a kept object with no row gets its date on publication.
            for identity in certification.get("date_before_work", ()):
                if (row := self.registered(identity)) is not None:
                    row["build_datetime"] = step.instant
        if "publish-registry" in succeeded:
            self._publish(step, certification)
        self._record_clustering(step, succeeded)
        if any(a.startswith("deregister-mirrors") for a in succeeded):
            from .bundles import build_metadata

            # Every mirror the Build copied in or built fresh stops being borrowed.
            built = {
                str(identity)
                for identity in build_metadata(step.plan).selection.deregistered
            }
            for tables in self.rows.values():
                if MIRROR.name in tables:
                    tables[MIRROR.name] = [
                        row
                        for row in tables[MIRROR.name]
                        if _identity_text(row) not in built
                    ]

    def _record_clustering(self, step: Step, succeeded) -> None:
        """Each Table's ``Cluster by`` record, where its own write succeeded."""

        declared = step.envelope.get("clustering", {}).get("in_place", {})
        for _, _, action in step.plan.actions():
            if not action.id.startswith("record-clustering-"):
                continue
            if action.id not in succeeded:
                continue
            identity = action.resource_node_id
            for row in self.table_rows(TABLE_DICTIONARY.name):
                if _identity_text(row) == identity:
                    row["cluster_by"] = ", ".join(declared[identity]) or None

    def clustering(self, identity: str) -> str | None:
        """What ``_.TableDictionary`` records one Table as clustered by."""

        return next(
            (
                row.get("cluster_by")
                for row in self.table_rows(TABLE_DICTIONARY.name)
                if _identity_text(row) == identity
            ),
            None,
        )

    def _registry(self, keep) -> None:
        for tables in self.rows.values():
            if REGISTRY.name in tables:
                tables[REGISTRY.name] = [
                    row for row in tables[REGISTRY.name] if keep(_identity_text(row))
                ]

    def _publish(self, step: Step, certification) -> None:
        """Registry and projected rows as publication wrote them."""

        from weaver.build_bundle.catalogue_actions import desired_catalogue
        from weaver.build_bundle.planner import certifiable_identities
        from weaver.catalogue.tables import PROJECTED_TABLES
        from weaver.declaration import parse_item_repository
        from weaver.locations import Location

        repository = parse_item_repository(Location(str(self.root)))
        targets = {
            WeaverItemId(t.logical_item_type, t.logical_item_name): t
            for t in step.plan.targets
            if t.logical_item_type
        }
        desired = desired_catalogue(
            repository, certifiable_identities(repository, targets), targets
        )
        # Publication leaves these Tables' clustering as the catalogue holds it.
        recorded = {
            identity: self.clustering(identity)
            for identity in step.envelope.get("clustering", {}).get("recorded", ())
        }
        published = set(certification.get("publish_after_success", ()))
        removed = set(certification.get("remove_on_publication", ()))
        kept = certification.get("keep_build_datetime", {})
        instant = step.instant or _now()
        self._registry(lambda identity: identity not in removed)
        for item, tables in desired.rows.items():
            if item not in targets:
                continue
            current = self.rows.setdefault(item, {})
            for table in PROJECTED_TABLES:
                if table == REGISTRY:
                    continue
                current[table.name] = [
                    {**row, "cluster_by": recorded[_identity_text(row)]}
                    if table == TABLE_DICTIONARY and _identity_text(row) in recorded
                    else dict(row)
                    for row in tables.get(table.name, ())
                ]
            for row in tables.get(REGISTRY.name, ()):
                identity = _identity_text(row)
                if identity in published:
                    # Publication columns are insert-only (catalogue.render):
                    # a row never withdrawn keeps its build datetime, and a
                    # dropped one whose change goes no further is inserted
                    # with its own.
                    present = self.registered(identity)
                    if present is not None:
                        stamp = present.get("build_datetime")
                    else:
                        stamp = kept.get(identity) or instant
                    self._merge(REGISTRY, {**row, "build_datetime": stamp})

    # --- between Builds -------------------------------------------------------------

    def load(self) -> None:
        """What a successful load of everything leaves: data, statuses, bookmarks."""

        for key in self.contents:
            self.contents[key] = "loaded"
        for row in self.table_rows(REGISTRY.name):
            if row.get("object_role") != "data" or row.get("object_type") not in (
                "table",
                "folder",
            ):
                continue
            scope = {
                name: row[name]
                for name in ("item_type", "item_name", "schema_name", "object_name")
            }
            self._merge(LOAD_STATUS, {**scope, "result": SUCCEEDED})
            self._merge(BOOKMARK, {**scope, "bookmark_datetime": LOADED_BOOKMARK})

    def tested(self, item: str, schema: str, name: str, result=SUCCEEDED) -> None:
        """What a test run leaves for one validation: its TestStatus row."""

        item_type, item_name = item.split("/")
        self._merge(
            TEST_STATUS,
            {
                "item_type": item_type,
                "item_name": item_name,
                "schema_name": schema,
                "object_name": name,
                "test_type": "test",
                "result": result,
            },
        )

    def test_status(self, item: str, schema: str, name: str) -> str | None:
        """One validation's TestStatus result, as the catalogue holds it."""

        item_type, item_name = item.split("/")
        return next(
            (
                row.get("result")
                for row in self.table_rows(TEST_STATUS.name)
                if (row["item_type"], row["item_name"]) == (item_type, item_name)
                and (row["schema_name"], row["object_name"]) == (schema, name)
            ),
            None,
        )

    def content(self, target: str, area: str, name: str) -> str | None:
        return self.contents.get((target, area, name.casefold()))

    def status(self, identity: str) -> tuple[str | None, str | None]:
        """``(LoadStatus result, bookmark)`` for one object, as the catalogue holds."""

        found = [None, None]
        for index, table in enumerate((LOAD_STATUS, BOOKMARK)):
            for row in self.table_rows(table.name):
                if _identity_text(row) == identity:
                    found[index] = row.get(
                        "result" if index == 0 else "bookmark_datetime"
                    )
        return found[0], found[1]

    def registered(self, identity: str) -> dict | None:
        return next(
            (
                row
                for row in self.table_rows(REGISTRY.name)
                if _identity_text(row) == identity
            ),
            None,
        )


def _identity_text(row: Mapping) -> str:
    from weaver.catalogue.state import _row_identity

    item = WeaverItemId(str(row["item_type"]), str(row["item_name"]))
    return str(_row_identity(item, row, str(row.get("object_type") or "table")))


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


def is_sentinel(bookmark) -> bool:
    return bookmark == BOOKMARK_SENTINEL_TEXT


__all__ = ["LOADED_BOOKMARK", "Failing", "Lifecycle", "Step", "is_sentinel"]
