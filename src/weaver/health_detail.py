"""What the catalogue recorded about a Health finding.

A finding says what is wrong. Its detail carries the evidence the catalogue
already holds about why: the ``_.Log`` row the subject's current status was
written with, the declared rule of a validation, and the upstream object whose
state left this one without data. It lets a reader of the published report
diagnose a failure without querying the catalogue.

Recorded text is kept as the catalogue holds it; anyone who can run Health
can already read it there. Each text and each detail is capped in size, so one
long stack trace cannot swamp a report.

The catalogue records no traceback and no failing rows: a run keeps validation
diagnostics out of durable evidence. What a detail carries is what an error's
recorded text and a validation's recorded counts say.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field, replace
from typing import Mapping, Sequence

from .run.result import counted, validation_counts

#: The most characters one finding's detail occupies as JSON.
DETAIL_LIMIT = 4096
#: The most characters an error's first line, a recorded message or a
#: description keeps.
TEXT_LIMIT = 500
#: The most characters and lines kept of an error's text after its first line.
TRACE_LIMIT = 2048
TRACE_LINES = 20
#: The most recorded run messages one detail keeps.
MESSAGE_LIMIT = 5
#: How a cut text ends.
ELLIPSIS = "…"

#: The counts a run records for its result, in the order a detail keeps them.
_COUNTS = (
    "failure_count",
    "missing_count",
    "unexpected_count",
    "violation_count",
    "rows_rejected",
)


# --- capping ------------------------------------------------------------------


def _cut(text: str | None, limit: int = TEXT_LIMIT) -> str | None:
    if text is None or len(text) <= limit:
        return text
    return text[: limit - len(ELLIPSIS)] + ELLIPSIS


def capped_text(text, limit: int = TEXT_LIMIT) -> str | None:
    """``text`` stripped and capped at ``limit``, or ``None`` when it is blank."""

    value = str(text).strip() if text is not None else ""
    return _cut(value, limit) if value else None


# --- the detail ---------------------------------------------------------------


@dataclass(frozen=True)
class RecordedError:
    """The error a run recorded for this object's current status.

    ``message`` is the error's first line and ``trace`` the lines after it,
    as recorded; ``code`` is the run's message code when the run wrote one.
    """

    message: str
    type: str | None = None
    code: str | None = None
    trace: str | None = None

    def to_mapping(self) -> dict:
        return {
            "type": self.type,
            "code": self.code,
            "message": self.message,
            "trace": self.trace,
        }


@dataclass(frozen=True)
class Cause:
    """The upstream object whose state left this one without data."""

    object_id: str
    status: str

    def to_mapping(self) -> dict:
        return {"object_id": self.object_id, "status": self.status}


@dataclass(frozen=True)
class Rule:
    """What a validation declares it checks."""

    kind: str
    description: str | None = None
    primary_key: tuple[str, ...] = ()

    def to_mapping(self) -> dict:
        return {
            "kind": self.kind,
            "description": self.description,
            "primary_key": list(self.primary_key),
        }


@dataclass(frozen=True)
class FindingDetail:
    """Evidence for one finding. Every text in it is capped."""

    error: RecordedError | None = None
    rule: Rule | None = None
    counts: Mapping[str, int] = field(default_factory=dict)
    caused_by: tuple[Cause, ...] = ()
    #: The run's other recorded messages: ``severity``, ``code``, ``message``.
    messages: tuple[Mapping[str, str | None], ...] = ()
    #: Whether something was left out to keep within :data:`DETAIL_LIMIT`.
    truncated: bool = False

    def summary(self, beside: str = "") -> str | None:
        """One short line for a human reader, or ``None`` with nothing to add
        to ``beside``, the finding's own message."""

        if self.error is not None:
            return _cut(self.error.message, 160)
        if self.counts:
            return _counts_summary(self.counts)
        causes = [each for each in self.caused_by if each.object_id not in beside]
        if causes:
            return f"caused by {causes[0].object_id} ({causes[0].status})"
        if self.messages:
            return _cut(self.messages[0].get("message"), 160)
        return None

    def to_mapping(self) -> dict:
        return {
            "error": None if self.error is None else self.error.to_mapping(),
            "rule": None if self.rule is None else self.rule.to_mapping(),
            "counts": dict(self.counts),
            "caused_by": [each.to_mapping() for each in self.caused_by],
            "messages": [dict(each) for each in self.messages],
            "truncated": self.truncated,
        }


def _counts_summary(counts: Mapping[str, int]) -> str:
    """The counts in a test run's words.

    A validation's failure count totals its missing, unexpected or violating
    rows, so it is said only when the run recorded none of those.
    """

    phrase = validation_counts(
        missing=counts.get("missing_count"),
        unexpected=counts.get("unexpected_count"),
        violations=counts.get("violation_count"),
    )
    parts = [phrase] if phrase else []
    if phrase is None and "failure_count" in counts:
        parts.append(counted(counts["failure_count"], "failing row"))
    if "rows_rejected" in counts:
        parts.append(f"{counts['rows_rejected']} rejected")
    parts.extend(
        f"{count} {name}" for name, count in counts.items() if name not in _COUNTS
    )
    return ", ".join(parts)


def finding_detail(
    *,
    log: Mapping[str, object] | None = None,
    error: bool = False,
    counts: Mapping[str, int | None] | None = None,
    rule: Rule | None = None,
    caused_by: Sequence[tuple[str, str]] = (),
) -> FindingDetail | None:
    """A finding's detail, or ``None`` when there is nothing to say.

    ``log`` is the ``_.Log`` row behind the subject's current status. ``error``
    says that status is a failure of the subject's own, so the row's text is
    its error; otherwise the row contributes its recorded messages only.
    ``counts`` are the status row's own counts, overlaid by what the row records.
    """

    details = _details(log)
    recorded = details.get("rows") if isinstance(details.get("rows"), dict) else {}
    messages = [
        each
        for each in details.get("messages") or ()
        if isinstance(each, dict) and each.get("severity") in ("error", "warning")
    ]
    found_error = None
    if error and log is not None:
        found_error = _error(log, recorded, messages)
        # The error stands for the run's error messages; its warnings stay.
        messages = [each for each in messages if each.get("severity") != "error"]
    # A recorded zero or blank says nothing, so it does not replace the status
    # row's own count.
    found_counts = {**_counted(counts), **_counted(recorded)}
    detail = FindingDetail(
        error=found_error,
        rule=rule,
        counts={name: found_counts[name] for name in _COUNTS if name in found_counts},
        caused_by=tuple(
            Cause(object_id=capped_text(name) or "", status=status)
            for name, status in caused_by
        ),
        messages=tuple(
            {
                "severity": str(each.get("severity")),
                "code": capped_text(each.get("code"), 100),
                "message": capped_text(each.get("message")),
            }
            for each in messages[:MESSAGE_LIMIT]
        ),
    )
    if detail == FindingDetail():
        return None
    return capped(detail)


def _counted(counts) -> dict[str, int]:
    """The known counts that are finite, non-zero numbers, as integers."""

    found = {}
    for name, value in (counts or {}).items():
        if name not in _COUNTS or isinstance(value, bool):
            continue
        if not isinstance(value, (int, float)) or not math.isfinite(value):
            continue
        if int(value):
            found[name] = int(value)
    return found


def capped(detail: FindingDetail, limit: int = DETAIL_LIMIT) -> FindingDetail:
    """``detail`` within ``limit`` characters of JSON.

    The error's trace goes first, then recorded messages from the last, then the
    error's message and the rule's description are shortened. Then causes go
    from the last, the primary key's columns from the last, and finally the
    remaining texts are cut further. What is left out marks the detail
    truncated.
    """

    def size(each: FindingDetail) -> int:
        return len(json.dumps(each.to_mapping(), ensure_ascii=False))

    if size(detail) <= limit:
        return detail
    detail = replace(detail, truncated=True)
    if detail.error is not None and detail.error.trace:
        detail = replace(detail, error=replace(detail.error, trace=None))
    while size(detail) > limit and detail.messages:
        detail = replace(detail, messages=detail.messages[:-1])
    if size(detail) > limit and detail.error is not None:
        detail = replace(
            detail, error=replace(detail.error, message=_cut(detail.error.message, 160))
        )
    if size(detail) > limit and detail.rule is not None:
        detail = replace(
            detail,
            rule=replace(detail.rule, description=_cut(detail.rule.description, 160)),
        )
    while size(detail) > limit and len(detail.caused_by) > 1:
        detail = replace(detail, caused_by=detail.caused_by[:-1])
    while size(detail) > limit and detail.rule is not None and detail.rule.primary_key:
        detail = replace(
            detail, rule=replace(detail.rule, primary_key=detail.rule.primary_key[:-1])
        )
    if size(detail) > limit:
        # Only single texts remain, each of which a long value can still fill.
        detail = replace(
            detail,
            error=None
            if detail.error is None
            else replace(
                detail.error,
                message=_cut(detail.error.message, 160) or "",
                type=_cut(detail.error.type, 100),
                code=_cut(detail.error.code, 100),
            ),
            rule=None
            if detail.rule is None
            else replace(
                detail.rule,
                kind=_cut(detail.rule.kind, 100) or "",
                description=_cut(detail.rule.description, 160),
            ),
            caused_by=tuple(
                replace(
                    each,
                    object_id=_cut(each.object_id, 160) or "",
                    status=_cut(each.status, 100) or "",
                )
                for each in detail.caused_by
            ),
        )
    if size(detail) > limit:
        # Escaped control characters can still overrun; the counts always fit.
        detail = FindingDetail(counts=detail.counts, truncated=True)
    return detail


def _details(log) -> dict:
    """The row's ``Details`` JSON. A Warehouse procedure writes none."""

    text = None if log is None else log.get("details")
    if not text:
        return {}
    try:
        found = json.loads(str(text))
    except ValueError:
        # Details are cut at the column's width, so a long one is not JSON.
        return {}
    return found if isinstance(found, dict) else {}


#: An exception class name leading an error's text, as ``KeyError: ...`` or
#: ``org.apache.spark.sql.AnalysisException: ...`` reads.
_ERROR_TYPE = re.compile(
    r"(?:^|\s)((?:[A-Za-z_][\w]*\.)*[A-Za-z_]\w*(?:Error|Exception|Exit|Interrupt|"
    r"Failure|Timeout))\s*:"
)


def _error(log, recorded, messages) -> RecordedError | None:
    """The recorded error text, split into its first line and what follows.

    The result's own ``error_message`` is preferred, because the run's message
    wraps it in a sentence naming the object the finding already names.
    """

    text = (
        str(recorded.get("error_message") or "").strip()
        or str(log.get("message") or "").strip()
    )
    lines = text.splitlines()
    if not lines:
        return None
    first, rest = lines[0], [line for line in lines[1:] if line.strip()]
    found = _ERROR_TYPE.search(first)
    code = next(
        (each.get("code") for each in messages if each.get("severity") == "error"),
        None,
    )
    # Indentation is how a trace reads, so it is kept.
    trace = "\n".join(line.rstrip() for line in rest[:TRACE_LINES])
    return RecordedError(
        message=capped_text(first) or "",
        type=None if found is None else found.group(1),
        code=capped_text(code, 100),
        trace=_cut(trace, TRACE_LIMIT) if trace else None,
    )


# --- finding the row ----------------------------------------------------------


class Evidence:
    """``_.Log`` rows behind current status, found by the status they explain."""

    def __init__(self, rows=()) -> None:
        self._rows: dict[tuple, list] = {}
        for row in rows:
            key = (
                str(row.get("task_type") or ""),
                str(row.get("workflow_id") or ""),
                str(row.get("schema_name") or ""),
                str(row.get("object_name") or ""),
            )
            self._rows.setdefault(key, []).append(row)

    def __bool__(self) -> bool:
        return bool(self._rows)

    def row(self, task_type: str, status, *, schema: str, name: str, target):
        """The row ``status`` was written with, or ``None``.

        Two items' objects may share a schema and name, so where several rows
        match, the one logged against this object's target is taken.
        """

        if status is None or not status.workflow_id:
            return None
        found = self._rows.get((task_type, status.workflow_id, schema, name), ())
        if len(found) > 1:
            here = str(target).casefold()
            found = [
                row
                for row in found
                if f"{row.get('target_type') or ''}/{row.get('target_name') or ''}".casefold()
                == here
            ] or found
        return found[-1] if found else None


__all__ = [
    "Cause",
    "DETAIL_LIMIT",
    "Evidence",
    "FindingDetail",
    "RecordedError",
    "Rule",
    "capped",
    "capped_text",
    "finding_detail",
]
