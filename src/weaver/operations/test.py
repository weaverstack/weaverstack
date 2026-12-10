"""Public ``weaver.test(...)`` operation.

Catalogue mode runs installed validations and records their results. File mode
runs validations from the project folder against deployed objects and records
nothing. Reports distinguish failed validations from validations that could not
be evaluated.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from ..catalogue.state import READABLE_TABLES
from ..catalogue.tables import LOAD_STATUS, TEST_STATUS
from ..declaration.model import WeaverItemId
from ..errors import CommandError
from ..selection import known_names, matching, name_patterns
from ..targets import lakehouse_names
from ..test_report import (
    FAILED,
    INVALID,
    ValidationNodeReport,
    ValidationRunReport,
    run_status,
)
from .items import requested_items, run_context_lines, run_scope
from .project import Project
from .workspace import operation_workspace

#: Kept local to avoid importing ``weaver.run`` eagerly; must match ``TEST_TASK``.
TASK_TYPE = "test"


def test(
    items: str | Sequence[str] | None = None,
    *,
    names: str | Sequence[str] | None = None,
    files: str | Path | Sequence[str | Path] | None = None,
    source=None,
    workspace: str | None = None,
    catalogue: str | Sequence[str] | None = None,
    environment: str | None = None,
    workspace_config: str | Path | None = None,
    dry_run: bool = False,
    stale: bool = False,
    concurrency: int | None = None,
    session=None,
) -> ValidationRunReport:
    """Run the Tests and Assumptions of the named items.

    With a Weaver catalogue this is catalogue mode: it runs the validations
    installed for the items and records TestStatus and Log. ``files``, or a
    workspace with no catalogue, selects file mode: validations are read from
    the project folder at ``source`` and run against the deployed objects, and
    nothing is recorded. An Expected source resolves through workspace
    configuration ``targets:`` in file mode.

    Naming no item runs every installed item in catalogue mode and every item in
    the project folder in file mode. ``PowerBI`` and ``PowerBI/<project>`` name
    the semantic models of the project folder.

    ``names`` are regular expressions, each matched against a whole validation
    ``Schema.Object``, ignoring case. Each must match something, and only the
    matches run, with their diagnostic rows.

    ``files`` are validation files, directories or glob patterns. A file the
    project folder declares runs against its own item; any other file runs
    against the one item named.

    ``source`` defaults to the current directory or Notebook Resources.

    ``stale`` runs only the validations ``weaver health`` does not call Green:
    never run, Pending, failed, errored or blocked, or passed before an object
    they read was loaded or built again. ``names`` still have to match. A
    current estate selects nothing, which succeeds. Stale selection reads
    recorded results, so it needs catalogue mode.

    ``catalogue`` names one catalogue, or several as ``Workspace/Warehouse/Name``.
    Several run as one test run: the catalogues supply context, ``items`` decide
    what runs as they do for ``weaver load``, each validation runs in its own
    workspace and is recorded in its own catalogue, and ``stale`` counts a load
    in any catalogue given. Validations from ``files`` run against one
    catalogue.

    A completed run returns its report whatever the validations found. The
    report distinguishes findings from validations that could not be evaluated.
    """

    from ..concurrency import validate_concurrency
    from .joined import is_joined

    validate_concurrency(concurrency)
    selected_names = tuple(text for text, _ in name_patterns(names, error=CommandError))
    selected_files = _files(files)
    if is_joined(catalogue):
        if selected_files:
            raise CommandError(
                "files run validations from one project folder against one "
                "catalogue. With several catalogues, select installed validations "
                "by item and name."
            )
        return _joined_test(
            items,
            tuple(catalogue),
            source=source,
            names=selected_names,
            workspace=workspace,
            environment=environment,
            workspace_config=workspace_config,
            dry_run=dry_run,
            stale=stale,
            concurrency=concurrency,
            session=session,
        )
    if not isinstance(catalogue, (str, type(None))):
        catalogue = next(iter(catalogue), None)
    resolved = operation_workspace(
        "test",
        workspace=workspace,
        catalogue=catalogue,
        environment=environment,
        workspace_config=workspace_config,
        session=session,
        needs_catalogue=False,
    )
    project = Project(source, resolved)
    requested = requested_items(items, what="test", project=project)
    from_files = bool(selected_files) or not resolved.catalogue
    if stale and selected_files:
        raise CommandError(
            "stale selects from recorded results, and validations run from "
            "files record none. Remove files, or stale."
        )
    if stale and not resolved.catalogue:
        from ..config import CATALOGUE_HINT

        raise CommandError(f"test --stale needs a Weaver catalogue. {CATALOGUE_HINT}.")

    from ..sessions.host import use_or_create_session

    with use_or_create_session(session, workspace=resolved) as opened:
        with opened.task(
            "Test (dry run)" if dry_run else "Test",
            ", ".join(map(str, requested))
            or ("every item" if from_files else "every installed item"),
        ) as frame:
            if from_files:
                report = run_source_test(
                    opened,
                    workspace=resolved,
                    project=project,
                    items=requested,
                    names=selected_names,
                    files=selected_files,
                    dry_run=dry_run,
                    concurrency=concurrency,
                )
            else:
                report = run_test(
                    opened,
                    workspace=resolved,
                    items=requested,
                    names=selected_names,
                    dry_run=dry_run,
                    stale=stale,
                    concurrency=concurrency,
                )
            frame.failed = not report.succeeded
            return report


def _joined_test(
    items,
    catalogues,
    *,
    source=None,
    names,
    workspace,
    environment,
    workspace_config,
    dry_run: bool,
    stale: bool,
    concurrency,
    session,
) -> ValidationRunReport:
    from ..sessions.host import use_or_create_session
    from .joined import default_request, requested_by_label, resolve_places

    home, places = resolve_places(
        "test",
        catalogues,
        workspace=workspace,
        workspace_config=workspace_config,
        environment=environment,
        session=session,
    )
    requested = (
        requested_by_label("test", items, places, home, project=Project(source, home))
        if items
        else default_request("test", places, home)
    )
    with use_or_create_session(session, workspace=home) as opened:
        with opened.task(
            "Test (dry run)" if dry_run else "Test", f"{len(places)} catalogues"
        ) as frame:
            report = run_joined_test(
                opened,
                home=home,
                places=places,
                requested=requested,
                names=names,
                dry_run=dry_run,
                stale=stale,
                concurrency=concurrency,
            )
            frame.failed = not report.succeeded
            return report


def run_joined_test(
    session,
    *,
    home,
    places,
    requested,
    names=(),
    dry_run: bool = False,
    stale: bool = False,
    concurrency: int | None = None,
) -> ValidationRunReport:
    """One test run across several catalogues, read once and run together."""

    from ..run import RunRequest, RunState
    from ..run.runner import needs_spark
    from .joined import (
        context_lines,
        offer_spark_homes,
        owned_items,
        places_mapping,
        read_run_places,
    )

    with session.step(f"Read {len(places)} catalogues"):
        state = RunState.joined(
            read_run_places(
                session,
                places,
                tables=(*READABLE_TABLES, TEST_STATUS, LOAD_STATUS) if stale else None,
            )
        )
    items = owned_items(state, requested, what="test")
    session.report(context_lines(state, items))
    selected = _stale_validations_across(session, state, items) if stale else None
    spark_workspace = offer_spark_homes(session, state, items)
    started = datetime.now(timezone.utc)
    request = RunRequest.test(
        items,
        names=names,
        selected=selected,
        dry_run=dry_run,
        # Validations are independent; a finding does not block the rest.
        fault_tolerant=True,
        concurrency=concurrency,
    )
    with session.step("Build run graph"):
        runner = validation_runner(home, state, request)
    targets = tuple(
        place.catalogue.dag().installations[item.value]
        for place in state.places
        for item in items
        if item.owner == place.label
    )
    _require_lakehouse_environment(
        session,
        workspace=home,
        targets=targets,
        dry_run=dry_run or not needs_spark(runner.graph),
    )
    run = _test_run(
        runner,
        workspace=home,
        started=started,
        arguments=lambda request: {
            "catalogue": state.catalogue.to_mapping(),
            "places": places_mapping(state),
            "request": request.to_mapping(),
            "started": started.isoformat(),
        },
    )
    return session.execute_run(run, workspace=spark_workspace)


def _stale_validations_across(session, state, items) -> tuple:
    """The requested validations not green, a load or build in any catalogue
    counting."""

    from ..health import assess_validations
    from ..joined_dag import Owned
    from .load import stale_context

    members, joined, statuses = stale_context(
        session, state, items, operation="test --stale"
    )
    selected = []
    for member in members:
        chosen = [item.value for item in items if item.owner == member.label]
        if not chosen:
            continue
        selected.extend(
            Owned(member.label, identity)
            for identity in assess_validations(
                member.catalogue,
                items=chosen,
                source=member.source,
                across=joined.across(member, statuses),
            ).unsettled_identities()
        )
    return tuple(selected)


def _files(files) -> tuple[str, ...]:
    if files is None:
        return ()
    values = (files,) if isinstance(files, (str, Path)) else tuple(files)
    return tuple(str(value) for value in values)


def run_test(
    session,
    *,
    workspace,
    items: Sequence[WeaverItemId],
    names: Sequence[str] = (),
    state=None,
    dry_run: bool = False,
    stale: bool = False,
    concurrency: int | None = None,
) -> ValidationRunReport:
    """Run installed validations through a prepared Session, and record them.

    ``state`` lets a caller provide an already-read catalogue snapshot.
    ``stale`` runs the validations the catalogue read does not call Green.

    The catalogue is read before Spark starts because it holds the physical
    target.
    """

    from ..run import RunRequest, RunState
    from ..run.runner import needs_spark
    from ..run.state import read_installed_catalogue

    with session.step("Read catalogue"):
        if state is None:
            state = RunState(
                catalogue=read_installed_catalogue(
                    session=session,
                    workspace=workspace,
                    # Stale selection compares recorded results with load state.
                    tables=(*READABLE_TABLES, TEST_STATUS, LOAD_STATUS)
                    if stale
                    else None,
                )
            )
        # Resolve an empty scope against the catalogue just read.
        items, installed = run_scope(
            state.catalogue.dag(), items, what="test", catalogue=workspace.catalogue
        )
    session.report(run_context_lines(workspace, items, installed))

    selected = None
    if stale:
        from ..health import assess_validations
        from .mirror import mirrored_source

        # A mirrored ancestor's load is recorded in the catalogue it mirrors.
        source = mirrored_source(
            state.catalogue,
            workspace=workspace,
            session=session,
            operation="test --stale",
            tables=(LOAD_STATUS,),
        )
        selected = assess_validations(
            state.catalogue, items=items, source=source
        ).unsettled_identities()
    targets = tuple(installed[item] for item in items)

    # Fabric requires a Lakehouse attachment before Spark starts.
    session.offer_spark_home(lakehouse_names(targets), workspace=workspace)
    started = datetime.now(timezone.utc)

    request = RunRequest.test(
        items,
        names=names,
        selected=selected,
        dry_run=dry_run,
        # Validations are independent; a finding does not block the rest.
        fault_tolerant=True,
        concurrency=concurrency,
    )
    with session.step("Build run graph"):
        runner = validation_runner(workspace, state, request)
    # Decided after selection, so a stale run with nothing to do needs no runtime.
    _require_lakehouse_environment(
        session,
        workspace=workspace,
        targets=targets,
        dry_run=dry_run or not needs_spark(runner.graph),
    )

    run = _test_run(
        runner,
        workspace=workspace,
        started=started,
        arguments=lambda request: {
            "catalogue": state.catalogue.to_mapping(),
            "request": request.to_mapping(),
            "started": started.isoformat(),
        },
    )
    return session.execute_run(run, workspace=workspace)


def run_source_test(
    session,
    *,
    workspace,
    project,
    items: Sequence[WeaverItemId],
    names: Sequence[str] = (),
    files: Sequence[str] = (),
    dry_run: bool = False,
    concurrency: int | None = None,
) -> ValidationRunReport:
    """Run validations from source through a prepared Session, recording nothing."""

    from ..run.entry import run_source_test_in_fabric
    from ..sessions.program import FabricRun
    from ..test_file import (
        file_validations,
        project_validations,
    )
    from .items import uncatalogued_target

    with session.step("Read validations"):
        validations = (
            file_validations(files, project=project, items=items)
            if files
            else project_validations(project, items)
        )
        validations = _named(validations, names)
    targets = tuple(
        dict.fromkeys(uncatalogued_target(workspace, each.item) for each in validations)
    )
    _require_lakehouse_environment(
        session, workspace=workspace, targets=targets, dry_run=dry_run
    )
    session.offer_spark_home(lakehouse_names(targets), workspace=workspace)

    started = datetime.now(timezone.utc)

    def on_lakehouse(validation) -> bool:
        return uncatalogued_target(workspace, validation.item).is_lakehouse

    def part(chosen) -> FabricRun:
        return FabricRun(
            name="test",
            needs_spark=not dry_run and any(map(on_lakehouse, chosen)),
            call=lambda here: execute_source_test(
                here,
                workspace=workspace,
                validations=chosen,
                started=started,
                dry_run=dry_run,
                collect=bool(names or files),
                concurrency=concurrency,
            ),
            entry=run_source_test_in_fabric,
            arguments=lambda: {
                "validations": [each.to_mapping() for each in chosen],
                "started": started.isoformat(),
                "dry_run": dry_run,
                "collect": bool(names or files),
                "concurrency": concurrency,
            },
            decode=_decoded,
            records_catalogue=False,
        )

    def divide():
        spark = tuple(e for e in validations if _source_reads_spark(workspace, e))
        rest = tuple(e for e in validations if not _source_reads_spark(workspace, e))
        return (part(rest), part(spark)) if rest and spark else None

    order = tuple((None, str(each.logical)) for each in validations)
    run = replace(
        part(validations),
        divide=divide,
        combine=lambda here, there: _combined(here, there, order=order),
    )
    return session.execute_run(run, workspace=workspace)


def execute_source_test(
    session,
    *,
    workspace,
    validations,
    started,
    dry_run=False,
    collect=False,
    concurrency=None,
) -> ValidationRunReport:
    from ..test_file import source_validation_nodes
    from .load import run_step

    with session.step(run_step(dry_run)):
        nodes = source_validation_nodes(
            session,
            workspace=workspace,
            validations=validations,
            started=started,
            dry_run=dry_run,
            collect=collect,
            concurrency=concurrency,
        )
    return _reported(
        nodes=nodes,
        started=started,
        workflow_id=None,
        dry_run=dry_run,
        workspace=workspace,
    )


def _named(validations, names: Sequence[str]):
    patterns = name_patterns(names, error=CommandError)
    if not patterns:
        return validations
    return matching(
        patterns,
        validations,
        name=lambda validation: validation.qualified,
        unmatched=lambda text: CommandError(
            f"no validation to run matches '{text}'. "
            + known_names(
                text,
                (each.qualified for each in validations),
                listing="the JSON of a test dry run",
                where="in the project",
            )
        ),
    )


def _test_run(runner, *, workspace, started, arguments):
    """A test run, which a client divides so validations needing no Spark do
    not wait for it.

    Validations are independent of one another, so a Warehouse or DAX
    validation runs on the client while Spark starts for the rest.
    ``arguments`` gives what Fabric is sent for a request.
    """

    from ..run.entry import run_test_in_fabric
    from ..run.runner import needs_spark
    from ..sessions.program import FabricRun

    def part(chosen) -> FabricRun:
        return FabricRun(
            name="test",
            needs_spark=not chosen.request.dry_run and needs_spark(chosen.graph),
            call=lambda here: execute_test(
                here, workspace=workspace, runner=chosen, started=started
            ),
            entry=run_test_in_fabric,
            arguments=lambda: arguments(chosen.request),
            decode=_decoded,
        )

    def divide():
        nodes = runner.graph.nodes
        spark = tuple(node for node in nodes if _reads_spark(node))
        rest = tuple(node for node in nodes if not _reads_spark(node))
        if not (rest and spark):
            return None
        return part(_narrowed(runner, rest)), part(_narrowed(runner, spark))

    # The order a run reports its nodes in, so a divided run reads as one.
    order = tuple((node.owner, str(node.logical_id)) for node in runner.graph.order())
    return replace(
        part(runner),
        divide=divide,
        combine=lambda here, there: _combined(here, there, order=order),
    )


def _source_reads_spark(workspace, validation) -> bool:
    """Whether a source validation runs Spark: one on a Lakehouse, or a DAX
    Test whose Expected source is a Lakehouse."""

    from .items import uncatalogued_target

    if uncatalogued_target(workspace, validation.item).is_lakehouse:
        return True
    expected = getattr(validation.source.document, "expected_source", None)
    return (
        expected is not None
        and uncatalogued_target(workspace, WeaverItemId.parse(expected)).is_lakehouse
    )


def _reads_spark(node) -> bool:
    """Whether a validation node runs Spark: a Lakehouse validation, or a DAX
    Test whose Expected source is a Lakehouse."""

    from ..run.resolution import SEMANTIC_VALIDATION, SPARK_KINDS

    if node.primitive_kind in SPARK_KINDS:
        return True
    expected = getattr(node.installed, "expected_target", None)
    return (
        node.primitive_kind == SEMANTIC_VALIDATION
        and expected is not None
        and expected.is_lakehouse
    )


def _narrowed(runner, nodes):
    """``runner`` over ``nodes`` alone, as a request Fabric can plan again."""

    from ..joined_dag import Owned
    from ..run import Runner

    request = replace(
        runner.request,
        selected=tuple(
            node.logical_id
            if node.owner is None
            else Owned(node.owner, node.logical_id)
            for node in nodes
        ),
    )
    return Runner(
        runner.state,
        request,
        workspace=runner.workspace,
        graph=replace(runner.graph, nodes=nodes),
    )


def _combined(here, there, *, order) -> ValidationRunReport:
    """One run's report from the reports of its two parts, in run order."""

    rank = {key: index for index, key in enumerate(order)}
    nodes = sorted(
        (*here.nodes, *there.nodes),
        key=lambda node: rank.get((node.catalogue, node.logical_id), len(rank)),
    )
    return replace(
        here,
        status=run_status(nodes),
        nodes=tuple(nodes),
        workflow_id=here.workflow_id or there.workflow_id,
        finished_at=there.finished_at or here.finished_at,
    )


def validation_runner(workspace, state, request):
    """The Runner for a test run."""

    from ..run import Runner

    return Runner(state, request, workspace=workspace)


def execute_test(session, *, workspace, runner, started) -> ValidationRunReport:
    """Execute a planned test run and record what it found, where ``session`` runs."""

    from ..run.runner import Lanes
    from .load import open_run_records, run_step

    record = (
        None
        if runner.request.dry_run
        else open_run_records(
            runner.state, workspace, task_type=TASK_TYPE, session=session
        )
    )
    with session.step(run_step(runner.request.dry_run)):
        result = runner.run(
            session=session,
            # Return diagnostics only for validations selected by name.
            dispatch=_dispatch_collecting(collect=bool(runner.request.names)),
            on_node=None if record is None else record.settled,
            # Validations are independent, so they run at once.
            lanes=Lanes.configured(workspace),
        )
    if record is not None:
        with session.step("Record what the run did"):
            record.flush()

    return _reported(
        nodes=tuple(_as_validation_node(node) for node in result.nodes),
        started=started,
        workflow_id=None if record is None else record.workflow_id,
        catalogues=result.catalogues,
        dry_run=runner.request.dry_run,
        workspace=workspace,
    )


def _decoded(carried: dict) -> ValidationRunReport:
    """A report Fabric returned, with the diagnostic rows that crossed beside it."""

    from dataclasses import replace

    report = ValidationRunReport.from_mapping(carried)
    diagnostics = carried.get("diagnostics") or {}
    return replace(
        report,
        nodes=tuple(
            replace(node, diagnostics=tuple(diagnostics[node.key]))
            if node.key in diagnostics
            else node
            for node in report.nodes
        ),
    )


def _dispatch_collecting(*, collect: bool):
    from ..run import dispatch_primitive

    def dispatch(node, **asked):
        return dispatch_primitive(node, collect=collect, **asked)

    return dispatch


def _require_lakehouse_environment(session, *, workspace, targets, dry_run: bool):
    """Require an Environment before planning a desktop Lakehouse run."""

    from ..sessions.base import CLIENT

    if dry_run or workspace.environment or not lakehouse_names(targets):
        return
    if session.position(workspace) != CLIENT:
        return
    target = next(target for target in targets if target.is_lakehouse)
    raise CommandError(
        f"{target} requires a Fabric Environment with Weaver installed. Pass "
        "--environment <Environment | Workspace/Environment>, or set environment "
        "in workspace configuration."
    )


def _as_validation_node(node) -> ValidationNodeReport:
    """Render work status as passed, failed or invalid validation state."""

    from ..run.result import INVALID as RUN_INVALID
    from ..run.result import SUCCEEDED, VALIDATED
    from ..test_report import PASSED, PLANNED

    if node.status == VALIDATED:
        status = PLANNED
    elif node.status == SUCCEEDED:
        status = PASSED
    elif node.status == RUN_INVALID or getattr(node, "raised", False):
        # A validation that could not run is invalid, not a data finding.
        status = INVALID
    else:
        status = FAILED
    result = getattr(node.result, "result", node.result)
    if status == INVALID and not _has_result_for_validation(node.role, result):
        result = _failed_validation_result(node, result)
    return ValidationNodeReport(
        logical_id=node.logical_id,
        kind=node.role or "Test",
        physical_target=node.physical_target,
        primitive_kind=node.primitive_kind,
        dispatch_location=str(getattr(node, "dispatch_location", None) or ""),
        status=status,
        executed=node.executed,
        messages=tuple(
            message.message if hasattr(message, "message") else str(message)
            for message in node.messages
        ),
        result=result,
        diagnostics=getattr(node.result, "diagnostics", None),
        started_at=node.started_at,
        finished_at=node.finished_at,
        catalogue=getattr(node, "catalogue", None),
    )


def _has_result_for_validation(kind, result) -> bool:
    from ..declaration.metadata import ASSUMPTION

    field = "violation_count" if kind == ASSUMPTION else "missing_count"
    return hasattr(result, field)


def _failed_validation_result(node, result):
    from ..declaration.metadata import ASSUMPTION
    from ..runtime.validation_result import AssumptionResult, TestResult

    message = getattr(result, "error_message", None) or "could not run"
    if node.role == ASSUMPTION:
        return AssumptionResult.failed_to_run(message)
    return TestResult.failed_to_run(message)


def _reported(
    *,
    nodes: Sequence[ValidationNodeReport],
    started: datetime,
    workflow_id: str | None,
    catalogues: tuple[str, ...] = (),
    dry_run: bool = False,
    workspace=None,
) -> ValidationRunReport:
    return ValidationRunReport(
        status=run_status(nodes),
        nodes=tuple(nodes),
        workflow_id=workflow_id,
        started_at=started.isoformat(),
        finished_at=datetime.now(timezone.utc).isoformat(),
        catalogues=catalogues,
        dry_run=dry_run,
        workspace=(
            None
            if workspace is None
            else str(getattr(workspace, "workspace", workspace))
        ),
    )


__all__ = ["TASK_TYPE", "run_joined_test", "run_source_test", "run_test", "test"]
