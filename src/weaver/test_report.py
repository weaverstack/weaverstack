"""Serialisable reports for validation runs.

Mappings retain counts and statuses. Targeted diagnostics remain local to the
report object because they may be large or contain sensitive data.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

from .representation import ReportAlias

#: The validation ran and found nothing.
PASSED = "passed"
#: The validation ran and found evidence, discrepancies, or violations.
FAILED = "failed"
#: The validation could not be evaluated. Not a failure of the data.
INVALID = "invalid"
#: Planned and not run, because the caller asked what would run.
PLANNED = "planned"

STATUSES = (PASSED, FAILED, INVALID, PLANNED)


@dataclass(frozen=True)
class ValidationNodeReport(ReportAlias):
    logical_id: str
    kind: str
    physical_target: str
    primitive_kind: str
    dispatch_location: str | None
    status: str
    executed: bool = False
    messages: tuple[str, ...] = ()
    result: Any = None
    started_at: str | None = None
    finished_at: str | None = None
    #: The rows, when a caller asked for one validation by name or by file.
    #: Excluded from :meth:`to_mapping`; diagnostics are not durable report data.
    diagnostics: Any = field(default=None, compare=False, repr=False)
    #: The label of the catalogue that recorded this validation, when several
    #: are joined. ``logical_id`` is local to it.
    catalogue: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.status in (PASSED, PLANNED)

    @property
    def key(self) -> str:
        """``logical_id``, qualified by its catalogue where several are joined."""

        return (
            f"{self.catalogue}::{self.logical_id}"
            if self.catalogue
            else self.logical_id
        )

    @classmethod
    def from_mapping(cls, payload: dict[str, Any]) -> "ValidationNodeReport":
        """Read a transported node report, which excludes diagnostic rows."""

        from .runtime.validation_result import AssumptionResult, TestResult

        kind = str(payload.get("kind") or "").strip()
        result: Any = None
        if "violation_count" in payload:
            result = AssumptionResult(
                violation_count=int(payload["violation_count"] or 0),
                error_message=payload.get("error_message"),
            )
        elif "missing_count" in payload:
            result = TestResult(
                missing_count=int(payload["missing_count"] or 0),
                unexpected_count=int(payload["unexpected_count"] or 0),
                error_message=payload.get("error_message"),
            )
        return cls(
            logical_id=payload["logical_id"],
            kind=kind.title(),
            physical_target=payload["physical_target"],
            primitive_kind=payload["primitive_kind"],
            dispatch_location=payload.get("dispatch_location"),
            status=payload["status"],
            executed=bool(payload.get("executed")),
            messages=tuple(payload.get("messages") or ()),
            result=result,
            started_at=payload.get("started_at"),
            finished_at=payload.get("finished_at"),
            catalogue=payload.get("catalogue"),
        )

    def to_mapping(self) -> dict[str, Any]:
        mapping: dict[str, Any] = {
            **({"catalogue": self.catalogue} if self.catalogue else {}),
            "logical_id": self.logical_id,
            "kind": self.kind.casefold(),
            "physical_target": self.physical_target,
            "primitive_kind": self.primitive_kind,
            "dispatch_location": self.dispatch_location,
            "status": self.status,
            "executed": self.executed,
            "messages": list(self.messages),
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }
        if self.result is not None:
            # Dispatch failures expose a row; validation results expose a mapping.
            shape = getattr(self.result, "to_mapping", None) or self.result.as_row
            mapping.update(shape())
        return mapping


@dataclass(frozen=True)
class ValidationRunReport(ReportAlias):
    status: str
    nodes: tuple[ValidationNodeReport, ...] = ()
    workflow_id: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    #: The catalogues a run across several read, in the order given.
    catalogues: tuple[str, ...] = ()
    #: Whether this report is a plan, and the Workspace it was planned in. Set
    #: by :func:`weaver.test` for :meth:`summary`; not part of the mapping.
    dry_run: bool = field(default=False, compare=False)
    workspace: str | None = field(default=None, compare=False)

    def summary(self) -> str:
        """The dry run's plan: which validations each item would run."""

        from .dry_run import render_plan

        return render_plan(test_frame(self))

    def __str__(self) -> str:
        return self.summary() if self.dry_run else repr(self)

    @property
    def succeeded(self) -> bool:
        """Return whether no validation failed or was invalid.

        A planned dry run is successful because it dispatches no validation.
        """

        return self.status in (PASSED, PLANNED)

    @property
    def failed_nodes(self) -> tuple[ValidationNodeReport, ...]:
        return tuple(node for node in self.nodes if node.status == FAILED)

    @property
    def invalid_nodes(self) -> tuple[ValidationNodeReport, ...]:
        return tuple(node for node in self.nodes if node.status == INVALID)

    def node(self, name: str) -> ValidationNodeReport:
        """One node by its logical ``Schema.Object``, for an interactive caller."""

        for node in self.nodes:
            if node.logical_id.rsplit("/", 1)[-1].casefold() == name.casefold():
                return node
        raise KeyError(name)

    def totals(self) -> dict[str, int]:
        missing = unexpected = violations = 0
        for node in self.nodes:
            result = node.result
            if result is None:
                continue
            missing += getattr(result, "missing_count", 0)
            unexpected += getattr(result, "unexpected_count", 0)
            violations += getattr(result, "violation_count", 0)
        return {
            "planned": len(self.nodes),
            "executed": sum(1 for node in self.nodes if node.executed),
            "passed": sum(1 for node in self.nodes if node.status == PASSED),
            "failed": len(self.failed_nodes),
            "invalid": len(self.invalid_nodes),
            "missing_count": missing,
            "unexpected_count": unexpected,
            "violation_count": violations,
        }

    @classmethod
    def from_mapping(cls, payload: dict[str, Any]) -> "ValidationRunReport":
        return cls(
            status=payload["status"],
            nodes=tuple(
                ValidationNodeReport.from_mapping(node)
                for node in payload.get("nodes") or ()
            ),
            workflow_id=payload.get("workflow_id"),
            started_at=payload.get("started_at"),
            finished_at=payload.get("finished_at"),
            catalogues=tuple(payload.get("catalogues") or ()),
        )

    def to_mapping(self) -> dict[str, Any]:
        return {
            **({"catalogues": list(self.catalogues)} if self.catalogues else {}),
            "status": self.status,
            "nodes": [node.to_mapping() for node in self.nodes],
            "totals": self.totals(),
            "workflow_id": self.workflow_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


def test_frame(report: ValidationRunReport) -> dict:
    """The plan structure :func:`weaver.dry_run.render_plan` renders for a
    dry-run test report. Validations read data and change none."""

    from .declaration.model import WeaverDocumentId
    from .dry_run import RUN
    from .errors import WeaverError

    items: dict[tuple, dict] = {}
    warnings: list[str] = []
    for node in report.nodes:
        try:
            identity = WeaverDocumentId.parse(node.logical_id)
            item, name = str(identity.item), identity.object_id.qualified
        except (WeaverError, ValueError):
            item, _, name = node.logical_id.rpartition("/")
        target = node.physical_target.partition("/")[2] or node.physical_target
        label = f"{node.catalogue}: {item}" if node.catalogue else item
        entry = items.setdefault(
            (node.catalogue, item, target),
            {"item": label, "target": target, "groups": [], "_kinds": {}},
        )
        kind = node.kind.casefold()
        group = entry["_kinds"].get(kind)
        if group is None:
            group = {"consequence": RUN, "kind": kind, "names": []}
            entry["_kinds"][kind] = group
            entry["groups"].append(group)
        group["names"].append(name)
        if node.status == INVALID:
            reason = "; ".join(node.messages) or getattr(
                node.result, "error_message", None
            )
            warnings.append(
                f"{name} cannot run: {reason}" if reason else f"{name} cannot run."
            )
    return {
        "command": "Test",
        "workspace": report.workspace,
        "items": [
            {key: value for key, value in entry.items() if key != "_kinds"}
            for entry in items.values()
        ],
        "empty": "Nothing to test.",
        "warnings": warnings,
        "totals": {RUN: len(report.nodes)} if report.nodes else {},
        "next": (
            "Run weaver test without --dry-run to run these validations."
            if report.nodes and report.succeeded
            else None
        ),
    }


def run_status(nodes: Sequence[ValidationNodeReport]) -> str:
    """Return the run status from node statuses, with invalid taking priority."""

    statuses = {node.status for node in nodes}
    if INVALID in statuses:
        return INVALID
    if FAILED in statuses:
        return FAILED
    if statuses == {PLANNED}:
        return PLANNED
    return PASSED


__all__ = [
    "FAILED",
    "INVALID",
    "PASSED",
    "PLANNED",
    "STATUSES",
    "ValidationNodeReport",
    "ValidationRunReport",
    "run_status",
    "test_frame",
]
